"""Read-only Harness monitor, conversation linker, and rollout turn parser.

Only surfaces Codex subagents launched through this plugin (either filtered to
the active Antigravity conversation or manually expanded to all subagents),
never mixing standalone Codex Desktop conversations into the sidebar list while
still reading ~/.codex state_5.sqlite and rollout logs strictly read-only to
preserve bidirectional Codex Desktop synchronization.
"""
from __future__ import annotations

from contextlib import closing, contextmanager
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import time

from .dispatch import read_state, tables as dispatch_tables, ticket_alive
from .plugin_config import redact
from .store import TERMINAL, plain_directory, read_json

try:
    import fcntl  # type: ignore
except ImportError:  # pragma: no cover - Windows
    fcntl = None

VALID_THREAD_ID = re.compile(r'^[A-Za-z0-9][A-Za-z0-9-]{7,127}$')
PANEL_HTML_CACHE: dict[str, tuple[tuple[int, int], str]] = {}
ROLLOUT_CACHE: dict[str, tuple[int, int, list[dict]]] = {}
LINKS_DB = 'monitor-links.sqlite3'
LINKS_SCHEMA_VERSION = 1

INTERNAL_PROMPT_TAIL_RE = re.compile(
    r'\n+Put exported deliverables inside this run-owned directory:[\s\S]*$',
    re.MULTILINE,
)


def codex_home_dir() -> Path:
    """Return the active Codex home directory (~/.codex or CODEX_HOME)."""
    raw = os.environ.get('CODEX_HOME')
    if raw and raw.strip():
        return Path(os.path.expandvars(raw)).expanduser().resolve()
    return (Path.home() / '.codex').expanduser().resolve()


def antigravity_brain_dir() -> Path | None:
    """Return the Antigravity brain directory when explicitly set or default."""
    explicit = os.environ.get('ANTIGRAVITY_BRAIN_DIR')
    if explicit and explicit.strip():
        return Path(os.path.expandvars(explicit)).expanduser().resolve()
    return (Path.home() / '.gemini' / 'antigravity' / 'brain').expanduser().resolve()


def normalize_fs_path(raw: str | None) -> str:
    """Strip Windows extended-length prefixes (\\\\?\\) for display and comparison."""
    if not raw or not isinstance(raw, str):
        return ''
    text = raw.strip()
    if text.startswith('\\\\?\\UNC\\'):
        return '\\\\' + text[8:]
    if text.startswith('\\\\?\\'):
        return text[4:]
    return text


def path_normkey(raw: str | None) -> str:
    clean = normalize_fs_path(raw)
    if not clean:
        return ''
    try:
        return os.path.normcase(os.path.abspath(clean))
    except OSError:
        return os.path.normcase(clean)


def file_uri(raw: str | None) -> str:
    clean = normalize_fs_path(raw)
    if not clean:
        return ''
    try:
        return Path(clean).resolve().as_uri()
    except (OSError, ValueError):
        return ''


def to_epoch_seconds(value) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        if num > 1e12:
            return num / 1000.0
        return num if num > 0 else None
    if isinstance(value, str) and value.strip():
        text = value.strip()
        if text.endswith('Z'):
            text = text[:-1] + '+00:00'
        try:
            return datetime.fromisoformat(text).timestamp()
        except ValueError:
            return None
    return None


def short_text(value: str | None, limit: int = 240) -> str:
    if not value or not isinstance(value, str):
        return ''
    collapsed = re.sub(r'\s+', ' ', value).strip()
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: max(0, limit - 1)] + '…'


def clip_text(value: str | None, limit: int = 4000) -> str:
    if not value or not isinstance(value, str):
        return ''
    if len(value) <= limit:
        return value
    return value[: max(0, limit - 14)] + '\n...[已截断]'


def clean_delegation_prompt(text: str | None) -> str:
    """Preserve Antigravity delegation content while removing internal runner scaffolding."""
    if not text or not isinstance(text, str):
        return ''
    stripped = text.strip()
    if (
        (
            stripped.startswith('# AGENTS.md instructions')
            or stripped.startswith('# Applications mentioned by the user')
            or stripped.startswith('# Files mentioned by the user')
        )
        and '## My request:' in stripped
    ):
        stripped = stripped.split('## My request:', 1)[1].strip()
    stripped = INTERNAL_PROMPT_TAIL_RE.sub('', stripped).strip()
    return stripped


def extract_single_line_title(prompt_text: str | None, codex_name: str = '', fallback_id: str = '') -> str:
    """Extract a crisp one-line title matching Codex Desktop sidebar aesthetics."""
    if codex_name and codex_name.strip():
        return short_text(codex_name.strip(), 120)
    cleaned = clean_delegation_prompt(prompt_text)
    if cleaned:
        lines = [line.strip() for line in cleaned.splitlines() if line.strip()]
        chosen = ''
        for line in lines:
            stripped = re.sub(r'^#+\s*', '', line).strip()
            normalized = stripped.rstrip(':：').strip().lower()
            if not stripped or normalized in {'task', 'my request', 'files mentioned by the user', 'applications mentioned by the user'}:
                continue
            if re.fullmatch(r'[-*_]{3,}', stripped):
                continue
            chosen = stripped
            break
        if chosen:
            return short_text(chosen, 120)
    return (fallback_id[:12] if fallback_id else 'Codex 子 Agent')


def safe_read_json(path: Path, default=None):
    try:
        return read_json(path, default, attempts=3)
    except (OSError, ValueError):
        return default


def safe_read_text(path: Path, *, max_bytes: int = 32768) -> str:
    try:
        with path.open('rb') as stream:
            data = stream.read(max_bytes + 1)
    except OSError:
        return ''
    truncated = len(data) > max_bytes
    text = data[:max_bytes].decode('utf-8', 'replace')
    if truncated:
        text += '\n...[已截断]'
    return text


def tail_lines(path: Path, *, max_bytes: int = 131072) -> list[str]:
    """Read complete UTF-8 lines from the tail of a log/JSONL file without locking."""
    try:
        size = path.stat().st_size
        with path.open('rb') as stream:
            skipped_head = False
            if size > max_bytes:
                stream.seek(size - max_bytes)
                skipped_head = True
            raw = stream.read(max_bytes + 1024)
    except OSError:
        return []
    text = raw.decode('utf-8', 'replace')
    lines = text.splitlines()
    if skipped_head and lines:
        lines = lines[1:]
    return [line for line in lines if line.strip()]


# ---------------------------------------------------------------------------
# Conversation <-> Run attribution links (monitor-links.sqlite3)
# ---------------------------------------------------------------------------

def _prompt_digest(text: str | None) -> str:
    if not text or not isinstance(text, str):
        return ''
    return hashlib.sha256(text.strip().encode('utf-8')).hexdigest()


def _init_links_db(db: sqlite3.Connection) -> None:
    db.executescript(f'''
        CREATE TABLE IF NOT EXISTS conversation_focus (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            conversation_id TEXT NOT NULL,
            title TEXT NOT NULL DEFAULT '',
            workspace TEXT NOT NULL DEFAULT '',
            updated_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS conversation_history (
            conversation_id TEXT PRIMARY KEY,
            title TEXT NOT NULL DEFAULT '',
            workspace TEXT NOT NULL DEFAULT '',
            updated_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS pending_dispatches (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            conversation_id TEXT NOT NULL,
            conversation_title TEXT NOT NULL DEFAULT '',
            workdir TEXT NOT NULL DEFAULT '',
            lane TEXT NOT NULL DEFAULT '',
            task_id TEXT NOT NULL DEFAULT '',
            prompt_hash TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS run_links (
            run_dir TEXT PRIMARY KEY,
            run_id TEXT NOT NULL DEFAULT '',
            conversation_id TEXT NOT NULL,
            conversation_title TEXT NOT NULL DEFAULT '',
            workdir TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_run_links_conv ON run_links(conversation_id, created_at DESC);
        PRAGMA user_version = {LINKS_SCHEMA_VERSION};
    ''')


@contextmanager
def _links_tx(shared_state: Path):
    shared_state = Path(shared_state)
    shared_state.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(shared_state / LINKS_DB, timeout=1.5)
    db.row_factory = sqlite3.Row
    try:
        db.execute('BEGIN IMMEDIATE')
        ver = db.execute('PRAGMA user_version').fetchone()[0]
        if ver < LINKS_SCHEMA_VERSION:
            _init_links_db(db)
        yield db
        db.commit()
    except BaseException:
        db.rollback()
        raise
    finally:
        db.close()


@contextmanager
def _links_ro(shared_state: Path):
    db_path = Path(shared_state) / LINKS_DB
    if not db_path.is_file():
        yield None
        return
    with closing(sqlite3.connect(db_path.as_uri() + '?mode=ro', uri=True, timeout=0.25)) as db:
        db.row_factory = sqlite3.Row
        yield db


def _extract_conv_title(payload: dict) -> str:
    raw = str(payload.get('lastUserInput') or '').strip()
    if raw:
        return short_text(raw, 80)
    transcript_raw = str(payload.get('transcriptPath') or '').strip()
    if transcript_raw:
        tpath = Path(transcript_raw)
        if tpath.is_file():
            try:
                with tpath.open('rb') as handle:
                    first = handle.read(8192).decode('utf-8', 'replace').splitlines()
                for line in first[:6]:
                    obj = json.loads(line)
                    if obj.get('source') == 'USER' and obj.get('content'):
                        return short_text(str(obj['content']), 80)
            except (OSError, ValueError):
                pass
    return ''


def record_conversation_focus(shared_state: Path, payload: dict) -> None:
    """Persist the currently active Antigravity conversation ID from any lifecycle hook."""
    conv = str(payload.get('conversationId') or '').strip()
    if not conv:
        return
    now = time.time()
    title = _extract_conv_title(payload)
    workspaces = payload.get('workspacePaths') or []
    workspace = normalize_fs_path(str(workspaces[0] if workspaces else (payload.get('cwd') or '')))
    with _links_tx(shared_state) as db:
        existing = db.execute('SELECT title, workspace FROM conversation_history WHERE conversation_id=?', (conv,)).fetchone()
        effective_title = title or (existing['title'] if existing else '')
        effective_ws = workspace or (existing['workspace'] if existing else '')
        db.execute(
            'INSERT OR REPLACE INTO conversation_focus VALUES (1, ?, ?, ?, ?)',
            (conv, effective_title, effective_ws, now),
        )
        db.execute(
            'INSERT OR REPLACE INTO conversation_history VALUES (?, ?, ?, ?)',
            (conv, effective_title, effective_ws, now),
        )


def record_hook_pre_tool_use(shared_state: Path, payload: dict) -> None:
    """Track conversation focus and pending Codex dispatches before execution."""
    record_conversation_focus(shared_state, payload)
    call = payload.get('toolCall') or {}
    if not isinstance(call, dict):
        return
    name = str(call.get('name') or '')
    args = call.get('args')
    if not isinstance(args, dict):
        return
    conv = str(payload.get('conversationId') or '').strip()
    if not conv:
        return
    tool_name = ''
    tool_args = {}
    if name == 'call_mcp_tool' and args.get('ServerName') in {'antigravity-efficiency_codex', 'codex-subagent_codex', 'codex'}:
        tool_name = str(args.get('ToolName') or '')
        tool_args = args.get('Arguments') if isinstance(args.get('Arguments'), dict) else {}
    elif any(suffix in name for suffix in ('codex_run', 'codex_start')):
        tool_name = 'codex_run' if 'codex_run' in name else 'codex_start'
        tool_args = args
    elif name == 'run_command':
        cmd = str(args.get('CommandLine') or args.get('command') or '')
        if 'codex_run.py' in cmd and any(op in cmd for op in (' run ', ' start ', ' resume ')):
            tool_name = 'cli_dispatch'
            tool_args = {'workdir': str(args.get('Cwd') or args.get('cwd') or payload.get('cwd') or '')}
    if tool_name not in {'codex_run', 'codex_start', 'cli_dispatch'}:
        return

    now = time.time()
    title = _extract_conv_title(payload)
    workdir = path_normkey(str(tool_args.get('workdir') or payload.get('cwd') or ''))
    lane = str(tool_args.get('lane') or '')
    task_id = str(tool_args.get('task_id') or '')
    prompt_hash = _prompt_digest(str(tool_args.get('task') or ''))
    with _links_tx(shared_state) as db:
        db.execute('DELETE FROM pending_dispatches WHERE created_at < ?', (now - 1800,))
        db.execute(
            '''INSERT INTO pending_dispatches
               (conversation_id, conversation_title, workdir, lane, task_id, prompt_hash, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)''',
            (conv, title, workdir, lane, task_id, prompt_hash, now),
        )


def link_submitted_run(shared_state: Path, req: dict, prompt_text: str, *, explicit_conversation_id: str = '') -> str:
    """Bind a freshly created run_dir to its originating Antigravity conversation."""
    run_dir = str(Path(req['run_dir']).resolve())
    run_id = str(req.get('run_id') or '')
    workdir = path_normkey(req.get('workdir'))
    lane = str(req.get('lane') or '')
    task_id = str(req.get('task_id') or '')
    p_hash = _prompt_digest(prompt_text)
    now = time.time()

    with _links_tx(shared_state) as db:
        existing = db.execute('SELECT conversation_id FROM run_links WHERE run_dir=?', (run_dir,)).fetchone()
        if existing and existing['conversation_id'] and not explicit_conversation_id:
            return str(existing['conversation_id'])

        conv = explicit_conversation_id.strip() if explicit_conversation_id else ''
        title = ''
        if not conv:
            rows = db.execute(
                'SELECT * FROM pending_dispatches WHERE created_at >= ? ORDER BY id DESC',
                (now - 60,),
            ).fetchall()
            matched_id = None
            for row in rows:
                if task_id and row['task_id'] == task_id:
                    matched_id, conv, title = row['id'], row['conversation_id'], row['conversation_title']
                    break
                if p_hash and row['prompt_hash'] == p_hash and (not row['workdir'] or row['workdir'] == workdir):
                    matched_id, conv, title = row['id'], row['conversation_id'], row['conversation_title']
                    break
                if row['workdir'] == workdir and row['lane'] == lane:
                    matched_id, conv, title = row['id'], row['conversation_id'], row['conversation_title']
                    break
            if matched_id is not None:
                db.execute('DELETE FROM pending_dispatches WHERE id=?', (matched_id,))

        if conv:
            if not title:
                hist = db.execute('SELECT title FROM conversation_history WHERE conversation_id=?', (conv,)).fetchone()
                if hist:
                    title = hist['title']
            db.execute(
                'INSERT OR REPLACE INTO run_links VALUES (?, ?, ?, ?, ?, ?)',
                (run_dir, run_id, conv, title, workdir, float(req.get('created_at') or now)),
            )
            return conv
    return ''


def record_hook_post_tool_use(shared_state: Path, payload: dict) -> None:
    """Fallback run attribution when PostToolUse fires right after codex_run/codex_start."""
    record_conversation_focus(shared_state, payload)
    call = payload.get('toolCall') or {}
    if not isinstance(call, dict):
        return
    name = str(call.get('name') or '')
    if not any(tok in name for tok in ('codex_run', 'codex_start', 'call_mcp_tool', 'run_command')):
        return
    conv = str(payload.get('conversationId') or '').strip()
    if not conv:
        return
    runs_root = Path(shared_state) / 'runs'
    if not runs_root.is_dir():
        return
    args = call.get('args') if isinstance(call.get('args'), dict) else {}
    inner = args.get('Arguments') if name == 'call_mcp_tool' and isinstance(args.get('Arguments'), dict) else args
    task_id = str(inner.get('task_id') or '')
    workdir_key = path_normkey(str(inner.get('workdir') or payload.get('cwd') or ''))
    now = time.time()
    title = _extract_conv_title(payload)

    try:
        candidates = sorted((p for p in runs_root.iterdir() if p.is_dir()), key=lambda p: p.stat().st_mtime, reverse=True)[:12]
    except OSError:
        return
    with _links_tx(shared_state) as db:
        for rdir in candidates:
            rdir_str = str(rdir.resolve())
            if db.execute('SELECT 1 FROM run_links WHERE run_dir=?', (rdir_str,)).fetchone():
                continue
            req = safe_read_json(rdir / 'request.json')
            if not isinstance(req, dict):
                continue
            created = float(req.get('created_at') or 0)
            if now - created > 3650:
                continue
            if task_id and req.get('task_id') == task_id:
                pass
            elif workdir_key and path_normkey(req.get('workdir')) != workdir_key:
                continue
            elif now - created > 120:
                continue
            db.execute(
                'INSERT OR REPLACE INTO run_links VALUES (?, ?, ?, ?, ?, ?)',
                (rdir_str, str(req.get('run_id') or ''), conv, title, path_normkey(req.get('workdir')), created or now),
            )


def _detect_live_brain_conversation(shared_state: Path) -> tuple[str, float]:
    """Infer current Antigravity conversation from brain transcripts when running in default home."""
    default_state = (Path.home() / '.codex-subagent').expanduser().resolve()
    brain = antigravity_brain_dir()
    # Only scan ~/.gemini/antigravity/brain for production state or explicit override.
    if brain is None or (not os.environ.get('ANTIGRAVITY_BRAIN_DIR') and Path(shared_state).resolve() != default_state):
        return '', 0.0
    if not brain.is_dir():
        return '', 0.0
    best_id, best_mtime = '', 0.0
    try:
        for conv_dir in brain.iterdir():
            if not conv_dir.is_dir():
                continue
            tfile = conv_dir / '.system_generated' / 'logs' / 'transcript.jsonl'
            if tfile.is_file():
                mt = tfile.stat().st_mtime
                if mt > best_mtime:
                    best_mtime = mt
                    best_id = conv_dir.name
    except OSError:
        return '', 0.0
    return best_id, best_mtime


def detect_active_conversation(shared_state: Path, explicit: str = '') -> dict:
    """Resolve the active Antigravity conversation ID and recent conversation list."""
    if explicit and explicit.strip():
        return {'conversation_id': explicit.strip(), 'source': 'explicit', 'title': '', 'known_conversations': []}

    hook_conv, hook_title, hook_ts = '', '', 0.0
    known: list[dict] = []
    try:
        with _links_ro(shared_state) as db:
            if db is not None:
                row = db.execute('SELECT conversation_id, title, workspace, updated_at FROM conversation_focus WHERE id=1').fetchone()
                if row:
                    hook_conv = str(row['conversation_id'] or '')
                    hook_title = str(row['title'] or '')
                    hook_ts = float(row['updated_at'] or 0)
                hist = db.execute(
                    '''SELECT conversation_id, title, workspace, updated_at
                       FROM conversation_history ORDER BY updated_at DESC LIMIT 20'''
                ).fetchall()
                known = [dict(r) for r in hist]
    except sqlite3.Error:
        pass

    brain_conv, brain_ts = _detect_live_brain_conversation(shared_state)
    if brain_conv and brain_ts > hook_ts + 2.0:
        return {'conversation_id': brain_conv, 'source': 'brain_transcript', 'title': '', 'known_conversations': known}
    if hook_conv:
        return {'conversation_id': hook_conv, 'source': 'hook_focus', 'title': hook_title, 'known_conversations': known}
    if brain_conv:
        return {'conversation_id': brain_conv, 'source': 'brain_transcript', 'title': '', 'known_conversations': known}
    return {'conversation_id': '', 'source': 'none', 'title': '', 'known_conversations': known}


def _load_run_conversation_map(shared_state: Path) -> dict[str, tuple[str, str]]:
    """Return norm_run_dir -> (conversation_id, conversation_title) from links + v2 project_runs."""
    mapping: dict[str, tuple[str, str]] = {}
    try:
        with read_state(shared_state) as db:
            if db is not None:
                present = dispatch_tables(db)
                if {'project_runs', 'projects'} <= present:
                    rows = db.execute(
                        '''SELECT pr.run_dir, p.conversation, p.title
                           FROM project_runs pr JOIN projects p ON pr.project = p.key'''
                    ).fetchall()
                    for r in rows:
                        if r['run_dir'] and r['conversation']:
                            mapping[path_normkey(r['run_dir'])] = (str(r['conversation']), str(r['title'] or ''))
    except sqlite3.Error:
        pass
    try:
        with _links_ro(shared_state) as db:
            if db is not None:
                for r in db.execute('SELECT run_dir, conversation_id, conversation_title FROM run_links').fetchall():
                    if r['run_dir'] and r['conversation_id']:
                        mapping[path_normkey(r['run_dir'])] = (str(r['conversation_id']), str(r['conversation_title'] or ''))
    except sqlite3.Error:
        pass
    return mapping


# ---------------------------------------------------------------------------
# Non-destructive Codex ~/.codex read-only helpers
# ---------------------------------------------------------------------------

def writer_lock_status(codex_home: Path, thread_id: str | None) -> str:
    """Non-destructively probe ~/.codex/thread-writer-locks/<id>.lock."""
    if not thread_id or not VALID_THREAD_ID.fullmatch(thread_id):
        return 'unknown'
    lock_path = codex_home / 'thread-writer-locks' / f'{thread_id}.lock'
    if not lock_path.exists():
        return 'unlocked'
    if os.name == 'nt':
        try:
            with lock_path.open('rb') as stream:
                stream.read(1)
            return 'idle'
        except PermissionError:
            return 'locked'
        except OSError:
            return 'unknown'
    if fcntl is None:  # pragma: no cover
        return 'unknown'
    try:
        fd = os.open(str(lock_path), os.O_RDONLY)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return 'locked'
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            return 'idle'
        finally:
            os.close(fd)
    except OSError:
        return 'unknown'


def _open_codex_sqlite_ro(path: Path):
    if not path.is_file():
        return None
    uri = path.resolve().as_uri() + '?mode=ro'
    conn = sqlite3.connect(uri, uri=True, timeout=0.15)
    conn.row_factory = sqlite3.Row
    return conn


def _allowed_rollout_path(codex_home: Path, raw_path: str | None) -> Path | None:
    clean = normalize_fs_path(raw_path)
    if not clean:
        return None
    try:
        candidate = Path(clean).resolve(strict=True)
    except OSError:
        return None
    if not candidate.is_file():
        return None
    for folder in ('sessions', 'archived_sessions'):
        root = codex_home / folder
        try:
            if candidate.is_relative_to(root.resolve()):
                return candidate
        except OSError:
            continue
    return None


def _lookup_codex_metadata_by_threads(codex_home: Path, thread_ids: list[str]) -> dict[str, dict]:
    """Read-only lookup strictly for subagent thread_ids (never enumerates other desktop chats)."""
    unique = [tid for tid in dict.fromkeys(thread_ids) if tid and VALID_THREAD_ID.fullmatch(tid)]
    db_path = codex_home / 'state_5.sqlite'
    info: dict[str, dict] = {}
    if not unique or not db_path.is_file():
        return info
    try:
        with closing(_open_codex_sqlite_ro(db_path)) as conn:
            existing = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if 'threads' not in existing:
                return info
            project_by_id: dict[str, str] = {}
            if 'projects' in existing:
                for prow in conn.execute('SELECT id, name FROM projects'):
                    project_by_id[str(prow['id'])] = str(prow['name'] or '')
            placeholders = ','.join('?' for _ in unique)
            rows = conn.execute(
                f'''SELECT id, rollout_path, updated_at, updated_at_ms, created_at, created_at_ms,
                           cwd, name, title, model, reasoning_effort, tokens_used, project_id, git_branch
                    FROM threads WHERE id IN ({placeholders})''',
                unique,
            ).fetchall()
            for row in rows:
                tid = str(row['id'])
                rollout = _allowed_rollout_path(codex_home, row['rollout_path'])
                info[tid] = {
                    'thread_id': tid,
                    'name': str(row['name'] or '').strip(),
                    'title': short_text(str(row['title'] or ''), 120),
                    'cwd': normalize_fs_path(row['cwd']),
                    'model': str(row['model'] or ''),
                    'reasoning_effort': str(row['reasoning_effort'] or ''),
                    'tokens_used': int(row['tokens_used'] or 0),
                    'project_id': str(row['project_id'] or ''),
                    'project_name': project_by_id.get(str(row['project_id'] or ''), ''),
                    'git_branch': str(row['git_branch'] or ''),
                    'rollout_path': rollout,
                    'updated_at': to_epoch_seconds(row['updated_at_ms']) or to_epoch_seconds(row['updated_at']) or 0.0,
                }
            if 'thread_spawn_edges' in existing:
                for row in conn.execute(
                    f'''SELECT e.parent_thread_id, t.id, t.name, t.source, t.model, t.tokens_used, t.updated_at
                        FROM thread_spawn_edges e
                        JOIN threads t ON t.id = e.child_thread_id
                        WHERE e.parent_thread_id IN ({placeholders})
                        ORDER BY t.updated_at DESC''',
                    unique,
                ).fetchall():
                    parent = info.get(str(row['parent_thread_id']))
                    if parent is not None:
                        nick = ''
                        try:
                            nick = str((json.loads(row['source']).get('subagent') or {}).get('thread_spawn', {}).get('agent_nickname') or '')
                        except (ValueError, AttributeError):
                            pass
                        parent.setdefault('children', []).append({
                            'thread_id': str(row['id']),
                            'display_title': str(row['name'] or nick or str(row['id'])[:8]),
                            'model': str(row['model'] or ''),
                            'tokens_used': int(row['tokens_used'] or 0),
                            'writer_lock': writer_lock_status(codex_home, str(row['id'])),
                        })
    except sqlite3.Error:
        pass
    return info


# ---------------------------------------------------------------------------
# Harness Turn & Tool Parsing (events.jsonl + rollout-*.jsonl + queue_1.sqlite)
# ---------------------------------------------------------------------------

_ROLLOUT_LINE_KEYS = (
    b'task_started', b'task_complete', b'turn_aborted',
    b'UserMessage', b'AgentMessage', b'Reasoning',
    b'agent_message', b'function_call', b'custom_tool_call',
    b'CommandExecution', b'McpToolCall', b'FileChange', b'WebSearch',
    b'"role":"user"', b'"role": "user"', b'"type":"error"', b'"type": "error"',
)
_PROMPT_ENV_PREFIXES = ('<environment_context', '<skills_instructions', '<instructions>', '<turn_aborted')


def _extract_tool_output_text(raw_output) -> str:
    if isinstance(raw_output, str):
        return raw_output
    if isinstance(raw_output, list):
        parts = []
        for item in raw_output:
            if isinstance(item, dict) and isinstance(item.get('text'), str):
                parts.append(item['text'])
        return '\n'.join(parts)
    if isinstance(raw_output, dict):
        return json.dumps(raw_output, ensure_ascii=False)
    return str(raw_output or '')


def _extract_message_content(content) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and isinstance(item.get('text'), str):
                parts.append(item['text'])
        return ''.join(parts).strip()
    return ''


def _format_step_summary(name: str, args_text: str) -> str:
    text = args_text.strip()
    if text.startswith('{'):
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                for key in ('cmd', 'command', 'path', 'file', 'query', 'cell_id', 'url'):
                    if isinstance(obj.get(key), str) and obj[key].strip():
                        return short_text(obj[key], 140)
        except ValueError:
            pass
    return short_text(text, 140)


def _prompt_match_key(text: str | None) -> str:
    cleaned = clean_delegation_prompt(text)
    if not cleaned:
        return ''
    return re.sub(r'\s+', '', cleaned).casefold()[:40]


def read_queued_messages(codex_home: Path, thread_id: str | None) -> list[dict]:
    """Non-destructively read pending queued_items from ~/.codex/queue_1.sqlite."""
    if not thread_id or not VALID_THREAD_ID.fullmatch(thread_id):
        return []
    qdb = codex_home / 'queue_1.sqlite'
    if not qdb.is_file():
        return []
    items: list[dict] = []
    try:
        with closing(_open_codex_sqlite_ro(qdb)) as conn:
            if conn is None:
                return []
            existing = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if 'queued_items' not in existing:
                return []
            rows = conn.execute(
                '''SELECT id, payload_json, queue_order, created_at_ms
                   FROM queued_items WHERE thread_id = ?
                   ORDER BY queue_order ASC, created_at_ms ASC''',
                (thread_id,),
            ).fetchall()
            for row in rows:
                text = ''
                try:
                    pld = json.loads(row['payload_json'])
                    if isinstance(pld, dict):
                        ui = pld.get('UserInput') if isinstance(pld.get('UserInput'), dict) else pld
                        text = _extract_message_content(ui.get('content'))
                except (ValueError, AttributeError):
                    text = ''
                items.append({
                    'id': str(row['id']),
                    'source': 'codex_queue',
                    'source_label': 'Codex 队列（不抢锁排队）',
                    'text': clip_text(text or '(空消息)', 2000),
                    'created_at': to_epoch_seconds(row['created_at_ms']) or time.time(),
                })
    except sqlite3.Error:
        return []
    return items


def _lookup_queued_counts(codex_home: Path, thread_ids: list[str]) -> dict[str, int]:
    unique = [tid for tid in dict.fromkeys(thread_ids) if tid and VALID_THREAD_ID.fullmatch(tid)]
    qdb = codex_home / 'queue_1.sqlite'
    if not unique or not qdb.is_file():
        return {}
    counts: dict[str, int] = {}
    try:
        with closing(_open_codex_sqlite_ro(qdb)) as conn:
            if conn is None:
                return {}
            existing = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if 'queued_items' not in existing:
                return {}
            placeholders = ','.join('?' for _ in unique)
            for row in conn.execute(
                f'SELECT thread_id, COUNT(*) AS cnt FROM queued_items WHERE thread_id IN ({placeholders}) GROUP BY thread_id',
                unique,
            ):
                counts[str(row['thread_id'])] = int(row['cnt'] or 0)
    except sqlite3.Error:
        return {}
    return counts


def read_dispatch_queued_tickets(shared_state: Path, thread_id: str | None) -> list[dict]:
    """Read pending FIFO queue entries from Antigravity's dispatch-v1.sqlite3 for a thread."""
    if not thread_id or not VALID_THREAD_ID.fullmatch(thread_id):
        return []
    items: list[dict] = []
    try:
        with read_state(shared_state) as db:
            if db is None or not {'tickets', 'run_records'} <= dispatch_tables(db):
                return []
            rows = db.execute(
                '''SELECT t.run, t.lane, rr.dir
                   FROM tickets t
                   LEFT JOIN run_records rr ON rr.run_id = t.run
                   WHERE LOWER(t.thread) = LOWER(?) AND t.active = 0
                   ORDER BY t.seq ASC''',
                (thread_id,),
            ).fetchall()
            for row in rows:
                if not row['dir']:
                    continue
                rdir = Path(row['dir'])
                prompt_text = clean_delegation_prompt(safe_read_text(rdir / 'prompt.md', max_bytes=4096))
                req = safe_read_json(rdir / 'request.json', {})
                items.append({
                    'id': str(row['run']),
                    'source': 'dispatch_queue',
                    'source_label': '子 Agent 排班队列（不抢锁等待接力）',
                    'text': clip_text(prompt_text or f"run={row['run']}", 2000),
                    'created_at': float((req or {}).get('created_at') or time.time()),
                })
    except sqlite3.Error:
        return []
    return items


def queue_codex_message(
    codex_home: Path,
    thread_id: str,
    message: str,
    *,
    workdir: str = '',
    codex_path: str = '',
) -> dict:
    """Safely queue a follow-up message into Codex's queue_1.sqlite without grabbing thread-writer-locks."""
    if not thread_id or not VALID_THREAD_ID.fullmatch(thread_id):
        raise ValueError('无效的 thread_id，无法入队')
    clean_msg = (message or '').strip()
    if not clean_msg:
        raise ValueError('发送内容不能为空')
    from .backends import find_codex
    exe = find_codex(codex_path)
    cmd = [str(exe), 'queue', '--thread', thread_id, '--message', clean_msg]
    if workdir and Path(workdir).is_dir():
        cmd += ['-C', workdir]
    env = dict(os.environ)
    if codex_home:
        env['CODEX_HOME'] = str(codex_home)
    proc = subprocess.run(
        cmd,
        env=env,
        capture_output=True,
        text=True,
        encoding='utf-8',
        errors='replace',
        timeout=12,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or '').strip()
        raise RuntimeError(f'Codex 入队失败 (rc={proc.returncode}): {err[:400]}')
    return {
        'ok': True,
        'delivery': 'codex_queue',
        'thread_id': thread_id,
        'stdout': (proc.stdout or '').strip(),
    }


def _parse_runner_events_turn(run_dir: Path, run_meta: dict, res: dict) -> dict:
    """Build one clean Harness turn dict directly from runner files (prompt, events, last-message)."""
    events_path = run_dir / 'events.jsonl'
    lines = tail_lines(events_path, max_bytes=393286) if events_path.is_file() else []
    prompt_raw = safe_read_text(run_dir / 'prompt.md', max_bytes=16384)
    user_prompt = clean_delegation_prompt(prompt_raw)
    last_msg = str((res or {}).get('final_message') or '')
    if not last_msg:
        last_msg = safe_read_text(run_dir / 'last-message.md', max_bytes=24576).strip()

    steps_by_id: dict[str, dict] = {}
    steps_order: list[str] = []
    reasoning_parts: list[str] = []
    stream_reply = ''
    errors: list[str] = list((res or {}).get('errors') or ())
    completed_flag = False

    def upsert_step(key: str, data: dict) -> None:
        if key not in steps_by_id:
            steps_by_id[key] = data
            steps_order.append(key)
        else:
            steps_by_id[key].update({k: v for k, v in data.items() if v not in (None, '')})

    for idx, line in enumerate(lines):
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        etype = str(ev.get('type') or '')
        if etype in {'turn.completed', 'turn/completed'}:
            completed_flag = True
        elif etype in {'error', 'turn.failed'}:
            msg = str(ev.get('message') or ev.get('error') or '').strip()
            if msg and msg not in errors:
                errors.append(msg)
        elif etype in {'item.started', 'item.completed'} and isinstance(ev.get('item'), dict):
            item = ev['item']
            itype = str(item.get('type') or '')
            iid = str(item.get('id') or f'step-{idx}')
            is_done = etype == 'item.completed'
            if itype == 'reasoning':
                txt = str(item.get('text') or '').strip()
                if txt:
                    reasoning_parts.append(short_text(txt, 260))
            elif itype in {'agent_message', 'assistant_message'}:
                txt = str(item.get('text') or '').strip()
                if txt:
                    stream_reply = txt
            elif itype == 'command_execution':
                cmd = str(item.get('command') or 'command')
                code = item.get('exit_code')
                agg = str(item.get('aggregated_output') or '')
                upsert_step(f'{iid}:{idx if not item.get("id") else 0}', {
                    'id': iid,
                    'kind': 'command',
                    'name': '运行命令',
                    'summary': short_text(cmd, 150),
                    'input': clip_text(cmd, 1200),
                    'output': clip_text(agg, 1800),
                    'exit_code': code,
                    'status': str(item.get('status') or ('completed' if is_done else 'running')),
                })
            elif itype == 'mcp_tool_call':
                server = str(item.get('server') or '')
                tool = str(item.get('tool') or 'mcp')
                label = f'{server}/{tool}' if server else tool
                args = item.get('arguments')
                args_str = json.dumps(args, ensure_ascii=False) if isinstance(args, dict) else str(args or '')
                upsert_step(f'{iid}:{idx if not item.get("id") else 0}', {
                    'id': iid,
                    'kind': 'tool',
                    'name': label,
                    'summary': _format_step_summary(label, args_str),
                    'input': clip_text(args_str, 1000),
                    'output': clip_text(_extract_tool_output_text(item.get('result') or item.get('error') or ''), 1400),
                    'status': str(item.get('status') or ('completed' if is_done else 'running')),
                })
            elif itype == 'file_change':
                paths = [str(c.get('path') or '') for c in (item.get('changes') or ()) if isinstance(c, dict)]
                upsert_step(f'{iid}:{idx if not item.get("id") else 0}', {
                    'id': iid,
                    'kind': 'file_change',
                    'name': f'文件修改 ({len(paths)})',
                    'summary': ', '.join(paths[:4]) + (' …' if len(paths) > 4 else ''),
                    'input': '\n'.join(paths),
                    'output': '',
                    'status': str(item.get('status') or ('completed' if is_done else 'running')),
                })
            elif itype == 'web_search':
                q = str(item.get('query') or '')
                upsert_step(f'{iid}:{idx if not item.get("id") else 0}', {
                    'id': iid,
                    'kind': 'search',
                    'name': '网页检索',
                    'summary': short_text(q, 140),
                    'input': q,
                    'output': '',
                    'status': 'completed' if is_done else 'running',
                })
            elif itype == 'error':
                msg = str(item.get('message') or '').strip()
                if msg and 'unrecognized configuration setting' not in msg and msg not in errors:
                    errors.append(msg)

    steps = [steps_by_id[k] for k in steps_order]
    active = bool(run_meta.get('active'))
    reply_text = last_msg or stream_reply
    turn_done = (not active) or completed_flag
    # Hide reasoning summary once the reply is complete for a true Harness experience.
    reasoning_text = reasoning_parts[-1] if (active and not turn_done and reasoning_parts) or (active and not reply_text and reasoning_parts) else ''

    workdir = run_meta.get('workdir') or ''
    changed_files = []
    for f in (run_meta.get('changed_files') or []):
        full = str((Path(workdir) / f)) if workdir and not Path(f).is_absolute() else f
        changed_files.append({'path': f, 'uri': file_uri(full)})

    return {
        'id': run_meta['run_id'],
        'run_dir': str(run_dir),
        'source': 'antigravity',
        'trigger': 'exec',
        'lane': run_meta.get('lane') or '',
        'status': run_meta.get('status') or 'unknown',
        'active': active,
        'created_at': run_meta.get('created_at'),
        'user_prompt': clip_text(user_prompt, 12000),
        'prompt_timestamp': run_meta.get('created_at'),
        'steps': steps[-60:],
        'reasoning': reasoning_text,
        'assistant_reply': clip_text(reply_text, 16000),
        'reply_timestamp': run_meta.get('updated_at'),
        'changed_files': changed_files,
        'verification': (res or {}).get('verification'),
        'errors': errors[:8],
    }


def _parse_rollout_history(rollout_path: Path | None) -> list[dict]:
    """Stream and cache chronological turns from a Codex rollout-*.jsonl file."""
    if not rollout_path or not rollout_path.is_file():
        return []
    try:
        st = rollout_path.stat()
    except OSError:
        return []
    cache_key = str(rollout_path)
    cached = ROLLOUT_CACHE.get(cache_key)
    if cached and cached[0] == st.st_size and cached[1] == st.st_mtime_ns:
        return [dict(t, steps=[dict(s) for s in t['steps']], errors=list(t['errors'])) for t in cached[2]]

    turns: list[dict] = []
    turns_by_id: dict[str, dict] = {}
    call_lookup: dict[str, tuple[dict, str]] = {}
    current: dict | None = None

    def ensure_turn(turn_id: str = '', ts: float | None = None, trigger: str = '') -> dict:
        nonlocal current
        if turn_id and turn_id in turns_by_id:
            current = turns_by_id[turn_id]
            return current
        if current is None:
            current = {
                'turn_id': turn_id,
                'trigger': trigger,
                'started_at': ts,
                'completed_at': None,
                'user_prompt': '',
                'steps_by_id': {},
                'step_order': [],
                'cmd_summaries': {},
                'reasoning': '',
                'assistant_reply': '',
                'completed': False,
                'aborted': False,
                'errors': [],
            }
            turns.append(current)
            if turn_id:
                turns_by_id[turn_id] = current
        return current

    try:
        with rollout_path.open('rb') as stream:
            for idx, raw in enumerate(stream):
                if not any(k in raw for k in _ROLLOUT_LINE_KEYS):
                    continue
                try:
                    obj = json.loads(raw)
                except (ValueError, UnicodeError):
                    continue
                if not isinstance(obj, dict):
                    continue
                top = str(obj.get('type') or '')
                payload = obj.get('payload')
                if not isinstance(payload, dict):
                    continue
                sub = str(payload.get('type') or '')
                line_ts = to_epoch_seconds(obj.get('timestamp'))

                if top == 'event_msg':
                    tid = str(payload.get('turn_id') or '')
                    if sub == 'task_started':
                        attr = payload.get('turn_attribution') if isinstance(payload.get('turn_attribution'), dict) else {}
                        t = {
                            'turn_id': tid or f'turn-{idx}',
                            'trigger': str(attr.get('turn_trigger') or ''),
                            'started_at': to_epoch_seconds(payload.get('started_at')) or line_ts,
                            'completed_at': None,
                            'user_prompt': '',
                            'steps_by_id': {},
                            'step_order': [],
                            'cmd_summaries': {},
                            'reasoning': '',
                            'assistant_reply': '',
                            'completed': False,
                            'aborted': False,
                            'errors': [],
                        }
                        turns.append(t)
                        if t['turn_id']:
                            turns_by_id[t['turn_id']] = t
                        current = t
                        continue

                    target = turns_by_id.get(tid) if tid else current
                    if target is None:
                        target = ensure_turn(tid, line_ts)

                    if sub == 'task_complete':
                        target['completed'] = True
                        target['completed_at'] = to_epoch_seconds(payload.get('completed_at')) or line_ts
                        if payload.get('last_agent_message'):
                            target['assistant_reply'] = str(payload['last_agent_message'])
                    elif sub == 'turn_aborted':
                        target['completed'] = True
                        target['aborted'] = True
                        target['completed_at'] = line_ts
                    elif sub == 'agent_message' and payload.get('message'):
                        target['assistant_reply'] = str(payload['message'])
                    elif sub == 'error':
                        msg = str(payload.get('message') or '').strip()
                        if msg and msg not in target['errors']:
                            target['errors'].append(msg)
                    elif sub == 'item_completed' and isinstance(payload.get('item'), dict):
                        item = payload['item']
                        itype = str(item.get('type') or '')
                        if itype == 'UserMessage':
                            txt = clean_delegation_prompt(_extract_message_content(item.get('content')))
                            if txt:
                                target['user_prompt'] = txt
                        elif itype == 'Reasoning':
                            txt = ' '.join(str(x) for x in (item.get('summary_text') or ()) if x)
                            if txt:
                                target['reasoning'] = short_text(txt, 260)
                        elif itype == 'AgentMessage':
                            txt = _extract_message_content(item.get('content'))
                            if txt:
                                target['assistant_reply'] = txt
                        elif itype == 'CommandExecution':
                            cmd = str(item.get('command') or item.get('cmd') or '').strip()
                            summary = short_text(cmd, 140)
                            existing_cid = target['cmd_summaries'].get(summary)
                            if existing_cid and existing_cid in target['steps_by_id']:
                                if item.get('exit_code') is not None:
                                    target['steps_by_id'][existing_cid]['exit_code'] = item.get('exit_code')
                            elif cmd:
                                sid = str(item.get('id') or f'cmd-{idx}')
                                target['steps_by_id'][sid] = {
                                    'id': sid,
                                    'kind': 'command',
                                    'name': '运行命令',
                                    'summary': summary,
                                    'input': clip_text(cmd, 1000),
                                    'output': clip_text(str(item.get('aggregated_output') or ''), 1400),
                                    'exit_code': item.get('exit_code'),
                                    'status': str(item.get('status') or 'completed'),
                                }
                                target['step_order'].append(sid)
                                target['cmd_summaries'][summary] = sid
                        elif itype == 'FileChange':
                            paths = [str(c.get('path') or '') for c in (item.get('changes') or ()) if isinstance(c, dict)]
                            sid = str(item.get('id') or f'fc-{idx}')
                            target['steps_by_id'][sid] = {
                                'id': sid,
                                'kind': 'file_change',
                                'name': f'文件修改 ({len(paths)})',
                                'summary': ', '.join(paths[:4]) + (' …' if len(paths) > 4 else ''),
                                'input': '\n'.join(paths),
                                'output': '',
                                'status': str(item.get('status') or 'completed'),
                            }
                            target['step_order'].append(sid)
                        elif itype == 'WebSearch':
                            q = str(item.get('query') or '')
                            sid = str(item.get('id') or f'ws-{idx}')
                            target['steps_by_id'][sid] = {
                                'id': sid,
                                'kind': 'search',
                                'name': '网页检索',
                                'summary': short_text(q, 140),
                                'input': q,
                                'output': '',
                                'status': 'completed',
                            }
                            target['step_order'].append(sid)

                elif top == 'response_item':
                    target = ensure_turn('', line_ts)
                    if sub == 'message' and payload.get('role') == 'user':
                        raw_txt = _extract_message_content(payload.get('content'))
                        lower = raw_txt.lstrip().lower()
                        if raw_txt and not target['user_prompt'] and not lower.startswith(_PROMPT_ENV_PREFIXES):
                            if raw_txt.lstrip().startswith('# AGENTS.md instructions') and '## My request:' not in raw_txt:
                                continue
                            cleaned = clean_delegation_prompt(raw_txt)
                            if cleaned:
                                target['user_prompt'] = cleaned
                    elif sub in {'function_call', 'custom_tool_call'}:
                        cid = str(payload.get('call_id') or f'call-{idx}')
                        tname = str(payload.get('name') or 'tool')
                        raw_in = str(payload.get('arguments') or payload.get('input') or '')
                        summary = _format_step_summary(tname, raw_in)
                        kind = 'command' if tname in {'exec', 'exec_command', 'shell', 'bash'} else 'tool'
                        display_name = '运行命令' if kind == 'command' else tname
                        target['steps_by_id'][cid] = {
                            'id': cid,
                            'kind': kind,
                            'name': display_name,
                            'summary': summary,
                            'input': clip_text(raw_in, 1000),
                            'output': '',
                            'status': str(payload.get('status') or 'completed'),
                        }
                        target['step_order'].append(cid)
                        if kind == 'command' and summary:
                            target['cmd_summaries'].setdefault(summary, cid)
                        call_lookup[cid] = (target, cid)
                    elif sub in {'function_call_output', 'custom_tool_call_output'}:
                        cid = str(payload.get('call_id') or '')
                        owner = call_lookup.get(cid)
                        if owner is not None:
                            oturn, step_id = owner
                            oturn['steps_by_id'][step_id]['output'] = clip_text(
                                _extract_tool_output_text(payload.get('output')), 1400,
                            )
                    elif sub == 'reasoning':
                        texts = [str(x.get('text') or '') for x in (payload.get('summary') or ()) if isinstance(x, dict)]
                        joined = ' '.join(t for t in texts if t.strip())
                        if joined:
                            target['reasoning'] = short_text(joined, 260)
    except OSError:
        return []

    normalized: list[dict] = []
    for t in turns:
        steps = [t['steps_by_id'][k] for k in t['step_order'][-60:]]
        normalized.append({
            'turn_id': t['turn_id'],
            'trigger': t['trigger'],
            'started_at': t['started_at'],
            'completed_at': t['completed_at'],
            'user_prompt': t['user_prompt'],
            'steps': steps,
            'reasoning': t['reasoning'],
            'assistant_reply': t['assistant_reply'],
            'completed': t['completed'],
            'aborted': t['aborted'],
            'errors': t['errors'],
        })

    if len(ROLLOUT_CACHE) >= 24:
        ROLLOUT_CACHE.clear()
    ROLLOUT_CACHE[cache_key] = (st.st_size, st.st_mtime_ns, normalized)
    return [dict(t, steps=[dict(s) for s in t['steps']], errors=list(t['errors'])) for t in normalized]


def _peek_rollout_tail(rollout_path: Path | None) -> dict:
    """Fast ~1 ms read of rollout tail to detect newer Codex Desktop turns and live activity."""
    info = {
        'latest_ts': 0.0,
        'latest_prompt': '',
        'latest_reply': '',
        'latest_completed': False,
        'latest_aborted': False,
        'is_actively_streaming': False,
    }
    if not rollout_path or not rollout_path.is_file():
        return info
    try:
        mtime = rollout_path.stat().st_mtime
    except OSError:
        return info
    lines = tail_lines(rollout_path, max_bytes=98304)
    if not lines:
        return info

    last_start_idx = -1
    last_end_idx = -1
    for idx, line in enumerate(lines):
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        ts = to_epoch_seconds(obj.get('timestamp')) or 0.0
        top = str(obj.get('type') or '')
        payload = obj.get('payload')
        if not isinstance(payload, dict):
            continue
        sub = str(payload.get('type') or '')
        if top == 'event_msg':
            if sub == 'task_started':
                last_start_idx = idx
                info['latest_ts'] = max(info['latest_ts'], to_epoch_seconds(payload.get('started_at')) or ts)
                info['latest_completed'] = False
                info['latest_aborted'] = False
            elif sub == 'task_complete':
                last_end_idx = idx
                info['latest_ts'] = max(info['latest_ts'], to_epoch_seconds(payload.get('completed_at')) or ts)
                info['latest_completed'] = True
                if payload.get('last_agent_message'):
                    info['latest_reply'] = str(payload['last_agent_message'])
            elif sub == 'turn_aborted':
                last_end_idx = idx
                info['latest_ts'] = max(info['latest_ts'], ts)
                info['latest_aborted'] = True
                info['latest_completed'] = True
            elif sub == 'agent_message' and payload.get('message'):
                info['latest_reply'] = str(payload['message'])
                info['latest_ts'] = max(info['latest_ts'], ts)
            elif sub == 'item_completed' and isinstance(payload.get('item'), dict):
                item = payload['item']
                if item.get('type') == 'UserMessage':
                    txt = clean_delegation_prompt(_extract_message_content(item.get('content')))
                    if txt:
                        info['latest_prompt'] = txt
                        info['latest_ts'] = max(info['latest_ts'], ts)
                elif item.get('type') == 'AgentMessage':
                    txt = _extract_message_content(item.get('content'))
                    if txt:
                        info['latest_reply'] = txt
                        info['latest_ts'] = max(info['latest_ts'], ts)

    if last_start_idx > last_end_idx and (time.time() - mtime) < 120:
        info['is_actively_streaming'] = True
    return info


def enrich_thread_with_desktop(
    shared_state: Path,
    thread_id: str | None,
    *,
    baseline_updated_at: float = 0.0,
    codex_home: Path | None = None,
) -> dict:
    """Summarize Codex Desktop sync state and newer Desktop turns for main-Agent tools."""
    chome = codex_home or codex_home_dir()
    out = {
        'writer_lock': 'unknown',
        'desktop_updated_at': 0.0,
        'desktop_synced_ahead': False,
        'desktop_latest_prompt': '',
        'desktop_latest_reply': '',
        'queued_count': 0,
    }
    if not thread_id or not VALID_THREAD_ID.fullmatch(thread_id):
        return out
    out['writer_lock'] = writer_lock_status(chome, thread_id)
    out['queued_count'] = len(read_queued_messages(chome, thread_id)) + len(read_dispatch_queued_tickets(shared_state, thread_id))
    meta = _lookup_codex_metadata_by_threads(chome, [thread_id]).get(thread_id)
    if not meta:
        return out
    tail = _peek_rollout_tail(meta.get('rollout_path'))
    desktop_ts = max(float(meta.get('updated_at') or 0.0), float(tail.get('latest_ts') or 0.0))
    out['desktop_updated_at'] = desktop_ts
    out['desktop_synced_ahead'] = bool(desktop_ts > baseline_updated_at + 2.0)
    if tail.get('latest_prompt'):
        out['desktop_latest_prompt'] = short_text(tail['latest_prompt'], 240)
    if tail.get('latest_reply'):
        out['desktop_latest_reply'] = short_text(tail['latest_reply'], 600)
    return redact(out, additional=True)


# ---------------------------------------------------------------------------
# Subagent Snapshot & Detail Aggregators (Subagents ONLY, zero unrelated desktop chats)
# ---------------------------------------------------------------------------

def _read_single_run(
    run_dir: Path,
    codex_home: Path,
    *,
    ticket_info: dict | None = None,
    conv_link: tuple[str, str] = ('', ''),
    codex_meta: dict | None = None,
) -> dict | None:
    req = safe_read_json(run_dir / 'request.json')
    res = safe_read_json(run_dir / 'result.json')
    if not isinstance(res, dict) or not res.get('run_id'):
        return None
    req = req if isinstance(req, dict) else (res.get('request') if isinstance(res.get('request'), dict) else {})
    prog = safe_read_json(run_dir / 'progress.json', {})
    if not isinstance(prog, dict):
        prog = {}

    status = str(res.get('status') or 'unknown')
    if status not in TERMINAL:
        if ticket_info and not ticket_info.get('alive', True):
            status = 'lost'
        elif res.get('worker_pid'):
            from .cli import worker_alive
            from .processes import process_birth
            alive = worker_alive(res.get('worker_pid'))
            if alive and res.get('worker_birth'):
                try:
                    alive = process_birth(res['worker_pid']) == res['worker_birth']
                except OSError:
                    alive = None
            if alive is False:
                latest = safe_read_json(run_dir / 'result.json', {})
                if isinstance(latest, dict) and latest.get('status') in TERMINAL:
                    res = latest
                    status = str(res['status'])
                else:
                    status = 'lost'

    created_at = float(req.get('created_at') or run_dir.stat().st_mtime)
    duration_s = res.get('duration_s')
    if status not in TERMINAL:
        duration_s = round(max(0.0, time.time() - created_at), 1)
    thread_id = str(res.get('thread_id') or prog.get('thread_id') or req.get('resume') or '')
    merged_prog = res.get('progress') if isinstance(res.get('progress'), dict) else {}
    phase = str(prog.get('phase') or merged_prog.get('phase') or status)
    recent_action = str(prog.get('recent_action') or merged_prog.get('recent_action') or prog.get('detail') or '')
    tool_count = int(prog.get('completed_tool_count') or merged_prog.get('completed_tool_count') or len(res.get('tool_calls') or ()))

    prompt_head = safe_read_text(run_dir / 'prompt.md', max_bytes=2048)
    codex_name = (codex_meta or {}).get('name') or ''
    display_title = extract_single_line_title(prompt_head, codex_name=codex_name, fallback_id=str(res.get('run_id')))
    last_msg = str(res.get('final_message') or '') or safe_read_text(run_dir / 'last-message.md', max_bytes=1200)
    ephemeral = bool(req.get('ephemeral'))
    active = status not in TERMINAL
    lock_state = writer_lock_status(codex_home, thread_id) if thread_id else 'unknown'
    updated_at = float(prog.get('updated_at') or (created_at + float(duration_s or 0)))

    conv_id = str(req.get('conversation_id') or conv_link[0] or '')
    conv_title = str(conv_link[1] or '')

    return {
        'run_id': str(res.get('run_id')),
        'run_dir': str(run_dir),
        'display_title': display_title,
        'prompt_title': extract_single_line_title(prompt_head, codex_name='', fallback_id=str(res.get('run_id'))),
        'status': status,
        'active': active,
        'queued': bool(ticket_info and not ticket_info.get('active')),
        'phase': phase,
        'recent_action': recent_action,
        'completed_tool_count': tool_count,
        'dot_state': 'running' if active else 'none',
        'dot_hint': '',
        'thread_id': thread_id,
        'lane': str(req.get('lane') or ''),
        'workdir': normalize_fs_path(str(req.get('workdir') or '')),
        'backend': str(req.get('backend') or 'cli'),
        'model': str(req.get('model') or (codex_meta or {}).get('model') or ''),
        'effort': str(req.get('effort') or (codex_meta or {}).get('reasoning_effort') or ''),
        'sandbox': str(req.get('sandbox') or ''),
        'ephemeral': ephemeral,
        'desktop_synced': bool(not ephemeral and thread_id),
        'desktop_synced_ahead': False,
        'project_name': str((codex_meta or {}).get('project_name') or ''),
        'writer_lock': lock_state,
        'queued_count': 0,
        'run_count': 1,
        'conversation_id': conv_id,
        'conversation_ids': [conv_id] if conv_id else [],
        'conversation_title': conv_title,
        'created_at': created_at,
        'updated_at': updated_at,
        'duration_s': float(duration_s or 0),
        'last_message_preview': short_text(last_msg, 220),
        'changed_files': list(res.get('changed_files') or [])[:50],
        'usage': res.get('usage') if isinstance(res.get('usage'), dict) else {},
        'errors': list(res.get('errors') or [])[:10],
    }


def _compute_session_dot(session: dict, *, streaming_desktop: bool = False) -> tuple[str, str]:
    """Compute Codex Desktop-style dot semantics without pulsing on idle Desktop open locks."""
    if session.get('active') or streaming_desktop:
        hint = session.get('recent_action') or session.get('phase') or '运行中'
        return 'running', f'运行中 · {hint}'
    status = session.get('status')
    if status in TERMINAL - {'ok', 'cancelled'}:
        return 'error', f'异常状态: {status}'
    if (session.get('queued_count') or 0) > 0:
        return 'new', f"队列待处理 ({session['queued_count']})"
    if status == 'ok' and (time.time() - float(session.get('updated_at') or 0)) < 1800:
        return 'new', ('桌面端有新对话同步' if session.get('desktop_synced_ahead') else '刚刚完成')
    if session.get('desktop_synced_ahead'):
        return 'none', '已同步 Codex 桌面端最新对话'
    return 'none', ('已完成' if status == 'ok' else str(status))


def collect_monitor_snapshot(
    shared_state: Path,
    *,
    codex_home: Path | None = None,
    scope: str = 'current',
    conversation_id: str = '',
    workdir: str | None = None,
    search: str = '',
    limit: int = 40,
) -> dict:
    """Collect deduplicated Antigravity Codex subagent sessions (current conversation or all)."""
    chome = codex_home or codex_home_dir()
    runs_root = Path(shared_state) / 'runs'
    tickets_by_run: dict[str, dict] = {}
    dispatch_queued_by_thread: dict[str, int] = {}
    conv_map = _load_run_conversation_map(shared_state)
    focus = detect_active_conversation(shared_state, explicit=conversation_id)
    active_conv_id = focus['conversation_id']
    effective_scope = 'all' if scope == 'all' else 'current'

    try:
        with read_state(shared_state) as db:
            if db is not None and 'tickets' in dispatch_tables(db):
                for row in db.execute('SELECT * FROM tickets ORDER BY seq'):
                    tickets_by_run[str(row['run'])] = {
                        'seq': row['seq'],
                        'lane': row['lane'] or '',
                        'thread': row['thread'] or '',
                        'active': bool(row['active']),
                        'reconcile': bool(row['reconcile']),
                        'alive': ticket_alive(row),
                    }
                    if not row['active'] and row['thread']:
                        tkey = str(row['thread']).casefold()
                        dispatch_queued_by_thread[tkey] = dispatch_queued_by_thread.get(tkey, 0) + 1
    except sqlite3.Error:
        pass

    candidate_dirs: list[Path] = []
    if runs_root.is_dir():
        try:
            all_dirs = [p for p in runs_root.iterdir() if p.is_dir()]
            all_dirs.sort(key=lambda p: p.stat().st_mtime, reverse=True)
            candidate_dirs = all_dirs[: max(limit * 8, 250)]
        except OSError:
            candidate_dirs = []

    raw_runs: list[dict] = []
    thread_ids: list[str] = []
    for rdir in candidate_dirs:
        req_peek = safe_read_json(rdir / 'request.json', {})
        res_peek = safe_read_json(rdir / 'result.json', {})
        if isinstance(res_peek, dict):
            tid = str(res_peek.get('thread_id') or (req_peek.get('resume') if isinstance(req_peek, dict) else '') or '')
            if tid:
                thread_ids.append(tid)

    codex_meta_map = _lookup_codex_metadata_by_threads(chome, thread_ids)
    queued_counts_map = _lookup_queued_counts(chome, thread_ids)
    workdir_key = path_normkey(workdir)
    search_cf = search.strip().casefold()

    for rdir in candidate_dirs:
        res_peek = safe_read_json(rdir / 'result.json', {})
        if not isinstance(res_peek, dict) or not res_peek.get('run_id'):
            continue
        rid = str(res_peek.get('run_id'))
        req_peek = safe_read_json(rdir / 'request.json', {})
        tid = str(res_peek.get('thread_id') or (req_peek.get('resume') if isinstance(req_peek, dict) else '') or '')
        link = conv_map.get(path_normkey(str(rdir)), ('', ''))
        item = _read_single_run(
            rdir,
            chome,
            ticket_info=tickets_by_run.get(rid),
            conv_link=link,
            codex_meta=codex_meta_map.get(tid),
        )
        if item:
            raw_runs.append(item)

    if workdir_key:
        filtered_ws = []
        for item in raw_runs:
            ikey = path_normkey(item['workdir'])
            try:
                if ikey == workdir_key or Path(ikey).is_relative_to(Path(workdir_key)):
                    filtered_ws.append(item)
            except OSError:
                if ikey == workdir_key:
                    filtered_ws.append(item)
        raw_runs = filtered_ws

    # Deduplicate / group runs belonging to the same Codex subagent thread_id (matches Codex Desktop 1 row = 1 thread).
    groups: dict[str, list[dict]] = {}
    group_order: list[str] = []
    for item in raw_runs:
        gkey = item['thread_id'] or item['run_dir']
        if gkey not in groups:
            groups[gkey] = []
            group_order.append(gkey)
        groups[gkey].append(item)

    sessions: list[dict] = []
    for gkey in group_order:
        items = groups[gkey]
        # Prefer active run, else newest run by (updated_at, created_at).
        items_sorted = sorted(items, key=lambda r: (1 if r['active'] else 0, r['updated_at'], r['created_at']), reverse=True)
        rep = dict(items_sorted[0])
        conv_ids: list[str] = []
        for it in sorted(items, key=lambda r: r['created_at'], reverse=True):
            cid = it.get('conversation_id') or ''
            if cid and cid not in conv_ids:
                conv_ids.append(cid)
        rep['conversation_ids'] = conv_ids
        rep['conversation_id'] = conv_ids[0] if conv_ids else ''
        rep['run_count'] = len(items)
        rep['active'] = any(it['active'] for it in items)
        rep['created_at'] = min(it['created_at'] for it in items)

        tid = rep.get('thread_id') or ''
        cmeta = codex_meta_map.get(tid) or {}
        if cmeta.get('name'):
            rep['display_title'] = cmeta['name']
        else:
            rich = next((it['prompt_title'] for it in items_sorted if len(it.get('prompt_title') or '') >= 4), '')
            rep['display_title'] = rich or rep['display_title']

        streaming_desktop = False
        if tid and cmeta:
            q_cnt = queued_counts_map.get(tid, 0) + dispatch_queued_by_thread.get(tid.casefold(), 0)
            rep['queued_count'] = q_cnt
            c_updated = float(cmeta.get('updated_at') or 0.0)
            if c_updated > rep['updated_at'] + 2.0 or rep['status'] not in ('ok', 'running', 'queued'):
                tail = _peek_rollout_tail(cmeta.get('rollout_path'))
                tail_ts = max(c_updated, float(tail.get('latest_ts') or 0.0))
                if tail_ts > rep['updated_at'] + 2.0:
                    rep['desktop_synced_ahead'] = True
                    rep['updated_at'] = max(rep['updated_at'], tail_ts)
                    if tail.get('latest_reply'):
                        rep['last_message_preview'] = short_text(tail['latest_reply'], 220)
                    if tail.get('latest_completed') and not rep['active']:
                        rep['status'] = 'cancelled' if tail.get('latest_aborted') else 'ok'
                streaming_desktop = bool(tail.get('is_actively_streaming'))
                if streaming_desktop:
                    rep['status'] = 'running'

        rep['dot_state'], rep['dot_hint'] = _compute_session_dot(rep, streaming_desktop=streaming_desktop)
        sessions.append(rep)

    total_all = len(sessions)
    current_sessions = [s for s in sessions if active_conv_id and active_conv_id in (s.get('conversation_ids') or ())]
    scoped_runs = sessions if effective_scope == 'all' else current_sessions

    if search_cf:
        scoped_runs = [
            r for r in scoped_runs
            if search_cf in ' '.join([
                r['display_title'], r['thread_id'], r['run_id'], r['lane'],
                r['workdir'], r['last_message_preview'], r['status'],
            ]).casefold()
        ]

    scoped_runs.sort(key=lambda r: (0 if r['active'] else 1, -r['updated_at'], -r['created_at']))
    scoped_runs = scoped_runs[:limit]

    snapshot = {
        'generated_at': time.time(),
        'state_dir': str(shared_state),
        'codex_home': str(chome),
        'scope': effective_scope,
        'active_conversation_id': active_conv_id,
        'active_conversation_title': focus.get('title') or '',
        'active_conversation_source': focus.get('source') or 'none',
        'known_conversations': focus.get('known_conversations') or [],
        'desktop_sync_available': (chome / 'state_5.sqlite').is_file(),
        'counts': {
            'active_runs': sum(1 for r in scoped_runs if r['active']),
            'current_subagents': len(current_sessions),
            'all_subagents': total_all,
            'visible_subagents': len(scoped_runs),
            'desktop_synced': sum(1 for r in scoped_runs if r['desktop_synced']),
        },
        'runs': scoped_runs,
    }
    return redact(snapshot, additional=True)


def _merge_runs_and_rollout(
    related_dirs: list[Path],
    chome: Path,
    *,
    conv_map: dict,
    codex_meta: dict,
    rollout_turns: list[dict],
    rollout_mtime: float,
    lock_state: str,
) -> tuple[list[dict], dict | None, dict | None]:
    """Merge runner turns with full Codex rollout history chronologically without duplication."""
    run_turns: list[dict] = []
    latest_run_meta: dict | None = None
    latest_res: dict | None = None
    for rdir in related_dirs:
        res = safe_read_json(rdir / 'result.json', {})
        if not isinstance(res, dict) or not res.get('run_id'):
            continue
        link = conv_map.get(path_normkey(str(rdir)), ('', ''))
        rmeta = _read_single_run(rdir, chome, conv_link=link, codex_meta=codex_meta)
        if not rmeta:
            continue
        latest_run_meta = rmeta
        latest_res = res
        run_turns.append(_parse_runner_events_turn(rdir, rmeta, res))

    if not rollout_turns:
        run_turns.sort(key=lambda t: float(t.get('prompt_timestamp') or 0))
        return run_turns, latest_run_meta, latest_res

    matched_rollouts: set[int] = set()
    matched_runs: set[int] = set()

    # Pass 1: exact/prefix prompt match + near creation timestamp.
    for ri, rturn in enumerate(run_turns):
        rkey = _prompt_match_key(rturn.get('user_prompt'))
        rts = float(rturn.get('created_at') or 0)
        for j, cturn in enumerate(rollout_turns):
            if j in matched_rollouts:
                continue
            ckey = _prompt_match_key(cturn.get('user_prompt'))
            cts = float(cturn.get('started_at') or 0)
            if rkey and ckey and (rkey == ckey or rkey.startswith(ckey[:20]) or ckey.startswith(rkey[:20])):
                if not cts or not rts or abs(cts - rts) <= 300:
                    matched_runs.add(ri)
                    matched_rollouts.add(j)
                    rturn['_rollout_idx'] = j
                    break

    # Pass 2: fallback timing / synthetic promptless rollout match.
    for ri, rturn in enumerate(run_turns):
        if ri in matched_runs:
            continue
        rts = float(rturn.get('created_at') or 0)
        for j, cturn in enumerate(rollout_turns):
            if j in matched_rollouts:
                continue
            cts = float(cturn.get('started_at') or 0)
            if not cturn.get('user_prompt'):
                # Synthetic minimal rollout in test fixtures without UserMessage -> attach to active or newest run.
                if rturn.get('active') or ri == len(run_turns) - 1:
                    matched_runs.add(ri)
                    matched_rollouts.add(j)
                    rturn['_rollout_idx'] = j
                    break
            elif cturn.get('trigger') == 'exec' and cts and rts and -10 <= (cts - rts) <= 120:
                matched_runs.add(ri)
                matched_rollouts.add(j)
                rturn['_rollout_idx'] = j
                break

    merged: list[dict] = []
    any_run_active = any(r.get('active') for r in run_turns)

    for rturn in run_turns:
        j = rturn.pop('_rollout_idx', None)
        if j is not None:
            cturn = rollout_turns[j]
            if not rturn['steps'] and cturn['steps']:
                rturn['steps'] = cturn['steps']
            if cturn['assistant_reply']:
                if not rturn['assistant_reply'] or (rturn['status'] != 'ok' and cturn['completed']):
                    rturn['assistant_reply'] = clip_text(cturn['assistant_reply'], 16000)
            if cturn['completed'] and cturn['assistant_reply'] and not cturn['aborted'] and not rturn['active']:
                rturn['status'] = 'ok'
            if rturn['active'] and not cturn['completed'] and not rturn['reasoning'] and cturn['reasoning']:
                rturn['reasoning'] = cturn['reasoning']
            if cturn['completed'] or not rturn['active']:
                rturn['reasoning'] = ''
        merged.append(rturn)

    latest_dir_str = latest_run_meta['run_dir'] if latest_run_meta else ''
    for j, cturn in enumerate(rollout_turns):
        if j in matched_rollouts:
            continue
        if not cturn.get('user_prompt') and not cturn.get('assistant_reply') and not cturn.get('steps'):
            continue
        is_live_desktop = (
            not cturn['completed']
            and j == len(rollout_turns) - 1
            and not any_run_active
            and (time.time() - rollout_mtime < 120 if rollout_mtime else lock_state == 'locked')
        )
        merged.append({
            'id': f"rollout:{cturn['turn_id'] or j}",
            'run_dir': latest_dir_str,
            'source': 'desktop',
            'trigger': cturn.get('trigger') or 'composer',
            'lane': '',
            'status': 'running' if is_live_desktop else ('cancelled' if cturn.get('aborted') else ('ok' if cturn.get('completed') else 'incomplete')),
            'active': is_live_desktop,
            'user_prompt': clip_text(cturn.get('user_prompt'), 12000),
            'prompt_timestamp': cturn.get('started_at'),
            'steps': (cturn.get('steps') or [])[-60:],
            'reasoning': cturn.get('reasoning', '') if is_live_desktop else '',
            'assistant_reply': clip_text(cturn.get('assistant_reply'), 16000),
            'reply_timestamp': cturn.get('completed_at') or cturn.get('started_at'),
            'changed_files': [],
            'verification': None,
            'errors': (cturn.get('errors') or [])[:8],
        })

    merged.sort(key=lambda t: float(t.get('prompt_timestamp') or 0))
    return merged, latest_run_meta, latest_res


def read_session_detail(
    shared_state: Path,
    *,
    codex_home: Path | None = None,
    run_dir: str | None = None,
    thread_id: str | None = None,
) -> dict:
    """Build full Codex-Desktop-style Harness detail including all subsequent Desktop turns and queues."""
    if not (run_dir and str(run_dir).strip()) and not (thread_id and str(thread_id).strip()):
        raise ValueError('detail requires run_dir or thread_id')
    chome = codex_home or codex_home_dir()
    runs_root = (Path(shared_state) / 'runs').resolve()
    conv_map = _load_run_conversation_map(shared_state)

    selected_dir: Path | None = None
    if run_dir and str(run_dir).strip():
        cand = plain_directory(Path(run_dir).absolute())
        if cand.parent != runs_root:
            raise ValueError('run_dir must stay inside the configured shared runs directory')
        if not (cand / 'result.json').is_file():
            raise ValueError('missing result.json in run_dir')
        selected_dir = cand
        res0 = safe_read_json(cand / 'result.json', {})
        req0 = safe_read_json(cand / 'request.json', {})
        if not thread_id:
            thread_id = str((res0 or {}).get('thread_id') or (req0 or {}).get('resume') or '')

    if thread_id and not VALID_THREAD_ID.fullmatch(thread_id):
        raise ValueError('invalid thread_id format')

    # Gather all chronological runs belonging to this subagent thread
    related_dirs: list[Path] = []
    if thread_id and runs_root.is_dir():
        try:
            for p in sorted((d for d in runs_root.iterdir() if d.is_dir()), key=lambda d: d.stat().st_mtime):
                r_res = safe_read_json(p / 'result.json', {})
                r_req = safe_read_json(p / 'request.json', {})
                tid = str((r_res or {}).get('thread_id') or (r_req or {}).get('resume') or '')
                if tid == thread_id:
                    related_dirs.append(p.resolve())
        except OSError:
            pass
    if selected_dir and selected_dir not in related_dirs:
        related_dirs.append(selected_dir)

    if not related_dirs:
        raise ValueError('no matching subagent run directory found')

    codex_meta_map = _lookup_codex_metadata_by_threads(chome, [thread_id] if thread_id else [])
    codex_meta = codex_meta_map.get(thread_id or '', {})
    rollout_path = codex_meta.get('rollout_path')
    rollout_turns = _parse_rollout_history(rollout_path)
    try:
        rollout_mtime = rollout_path.stat().st_mtime if rollout_path and rollout_path.is_file() else 0.0
    except OSError:
        rollout_mtime = 0.0
    lock_state = writer_lock_status(chome, thread_id) if thread_id else 'unknown'

    turns, latest_run_meta, latest_res = _merge_runs_and_rollout(
        related_dirs,
        chome,
        conv_map=conv_map,
        codex_meta=codex_meta,
        rollout_turns=rollout_turns,
        rollout_mtime=rollout_mtime,
        lock_state=lock_state,
    )
    if not latest_run_meta:
        raise ValueError('run directory has no readable result')

    queued_items = read_queued_messages(chome, thread_id) + read_dispatch_queued_tickets(shared_state, thread_id)
    queued_items.sort(key=lambda x: float(x.get('created_at') or 0))
    latest_run_meta['queued_count'] = len(queued_items)
    latest_run_meta['run_count'] = len(related_dirs)
    latest_run_meta['total_turns'] = len(turns)
    if turns:
        last_t = turns[-1]
        latest_ts = float(last_t.get('reply_timestamp') or last_t.get('prompt_timestamp') or 0)
        if last_t.get('source') == 'desktop' and latest_ts > latest_run_meta['updated_at'] + 2.0:
            latest_run_meta['desktop_synced_ahead'] = True
            latest_run_meta['updated_at'] = max(latest_run_meta['updated_at'], latest_ts)
            if not latest_run_meta['active']:
                latest_run_meta['status'] = last_t.get('status') or 'ok'
        if last_t.get('active') and last_t.get('source') == 'desktop':
            latest_run_meta['active'] = True
            latest_run_meta['status'] = 'running'
    latest_run_meta['dot_state'], latest_run_meta['dot_hint'] = _compute_session_dot(
        latest_run_meta,
        streaming_desktop=bool(turns and turns[-1].get('active') and turns[-1].get('source') == 'desktop'),
    )

    latest_dir = Path(latest_run_meta['run_dir'])
    run_artifacts = []
    for fname in ('last-message.md', 'prompt.md', 'stderr.log', 'cli-stderr.log', 'result.json'):
        fpath = latest_dir / fname
        if fpath.is_file():
            run_artifacts.append({'name': fname, 'uri': file_uri(str(fpath))})

    changed_files = []
    seen_files = set()
    for t in turns:
        for cf in t.get('changed_files') or ():
            if cf['path'] not in seen_files:
                seen_files.add(cf['path'])
                changed_files.append(cf)

    detail = {
        'generated_at': time.time(),
        'run': latest_run_meta,
        'turns': turns,
        'queued_items': queued_items,
        'children': codex_meta.get('children') or [],
        'changed_files': changed_files,
        'diff_stat': (latest_res or {}).get('diff_stat'),
        'verification': (latest_res or {}).get('verification'),
        'run_artifacts': run_artifacts,
        'resume_command': f'codex exec resume {thread_id}' if thread_id else '',
    }
    return redact(detail, additional=True)


# ---------------------------------------------------------------------------
# HTML MCP App Bundler & Plain-Text Fallback
# ---------------------------------------------------------------------------

def _wrap_vendored_sdk(sdk_js: str) -> str:
    """Convert the single trailing ES export clause into an IIFE global binding."""
    match = re.search(r'\bexport\s*\{([^}]+)\}\s*;?\s*$', sdk_js)
    if not match:
        raise ValueError('vendored SDK is missing expected export clause')
    pairs = []
    for raw in match.group(1).split(','):
        part = raw.strip()
        if not part:
            continue
        if ' as ' in part:
            local, public = (token.strip() for token in part.split(' as ', 1))
        else:
            local = public = part
        pairs.append(f'{json.dumps(public)}:{local}')
    body = sdk_js[:match.start()]
    return f'window.__MCP_EXT_APPS__=(function(){{\n{body}\nreturn {{{",".join(pairs)}}};\n}})();'


def render_monitor_html(plugin_root: Path | None = None) -> str:
    """Assemble the self-contained MCP App HTML document with the vendored SDK inline."""
    root = (plugin_root or Path(__file__).resolve().parents[2]).resolve()
    html_path = root / 'assets' / 'panel.html'
    sdk_path = root / 'assets' / 'vendor' / 'ext-apps.min.js'
    if not html_path.is_file() or not sdk_path.is_file():
        raise FileNotFoundError('MCP App assets/panel.html or assets/vendor/ext-apps.min.js is missing')
    key = str(root)
    stamp = (html_path.stat().st_mtime_ns, sdk_path.stat().st_mtime_ns)
    cached = PANEL_HTML_CACHE.get(key)
    if cached and cached[0] == stamp:
        return cached[1]
    template = html_path.read_text(encoding='utf-8')
    sdk_js = sdk_path.read_text(encoding='utf-8')
    if '</script' in sdk_js.lower():
        raise ValueError('vendored SDK contains unsafe closing script tag')
    marker = '<!--__EXT_APPS_SDK__-->'
    if marker not in template:
        raise ValueError('panel.html is missing SDK insertion marker')
    wrapped_sdk = _wrap_vendored_sdk(sdk_js)
    assembled = template.replace(marker, f'<script id="ext-apps-sdk">\n{wrapped_sdk}\n</script>', 1)
    PANEL_HTML_CACHE[key] = (stamp, assembled)
    return assembled


def format_panel_summary_text(snapshot: dict) -> str:
    """Render concise plain-text fallback summary for CLI and non-UI hosts."""
    counts = snapshot.get('counts', {})
    scope_label = '全部 Antigravity 子 Agent' if snapshot.get('scope') == 'all' else '当前 Antigravity 会话子 Agent'
    conv = snapshot.get('active_conversation_id') or '未锁定'
    lines = [
        f"Codex 子 Agent 监控 [{scope_label}]（运行中 {counts.get('active_runs', 0)} · 当前会话 {counts.get('current_subagents', 0)} · 全部子 Agent {counts.get('all_subagents', 0)}）",
        f"当前 Antigravity 会话: {conv} · 桌面端同步库: {'已连接只读' if snapshot.get('desktop_sync_available') else '未检测到'}",
    ]
    runs = snapshot.get('runs') or []
    if not runs:
        lines.append('（当前范围内暂无 Codex 子 Agent；如需查看全部历史子 Agent，可在侧边栏手动开启『显示全部』）')
    else:
        lines.append('\n子 Agent 列表：')
        for r in runs[:12]:
            lane = f"[{r['lane']}] " if r.get('lane') else ''
            tid = f" · thread={r['thread_id'][:8]}" if r.get('thread_id') else ''
            ahead = ' · 桌面端有新对话' if r.get('desktop_synced_ahead') else ''
            lines.append(f"- {r['status']} {lane}{r.get('display_title', '')} ({r.get('run_count', 1)}轮/{r.get('duration_s', 0)}s{tid}{ahead})")
    return '\n'.join(lines)
