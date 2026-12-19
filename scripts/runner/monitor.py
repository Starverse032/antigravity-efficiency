"""Read-only Harness monitor, conversation linker, and rollout turn parser.

Only surfaces Codex subagents launched through this plugin (either filtered to
the active Antigravity conversation or manually expanded to all subagents),
never mixing standalone Codex Desktop conversations into the sidebar list while
still reading ~/.codex state_5.sqlite and rollout logs strictly read-only to
preserve bidirectional Codex Desktop synchronization.
"""
from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import dataclass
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
from .policy import plugin_tool
from .store import TERMINAL, plain_directory, read_json

try:
    import fcntl  # type: ignore
except ImportError:  # pragma: no cover - Windows
    fcntl = None

VALID_THREAD_ID = re.compile(r'^[A-Za-z0-9][A-Za-z0-9-]{7,127}$')
PANEL_HTML_CACHE: dict[str, tuple[tuple[int, int], str]] = {}
ROLLOUT_CACHE: dict[str, tuple[int, int, list[dict]]] = {}
LINKS_DB = 'monitor-links.sqlite3'
LINKS_SCHEMA_VERSION = 2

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


def _read_owned_text(run_dir: Path, filename: str, *, max_bytes: int) -> str:
    path = run_dir / filename
    return safe_read_text(path, max_bytes=max_bytes) if path.resolve() == path else ''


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
    db_path = (Path(shared_state) / LINKS_DB).absolute()
    if not db_path.is_file() or db_path.resolve() != db_path:
        yield None
        return
    with closing(sqlite3.connect(db_path.as_uri() + '?mode=ro', uri=True, timeout=0.25)) as db:
        db.row_factory = sqlite3.Row
        yield db


def panel_conversation_id(value: str | None) -> str:
    if not isinstance(value, str) or len(value) > 240 or any(ord(char) < 32 for char in value):
        return ''
    return value.strip()


def record_hook_pre_tool_use(shared_state: Path, payload: dict) -> None:
    """Track only a pending dispatch identity; never read the conversation transcript."""
    call = payload.get('toolCall') or {}
    if not isinstance(call, dict):
        return
    tool_name, args = plugin_tool(call)
    if tool_name not in {'codex_run', 'codex_start'}:
        return
    conv = panel_conversation_id(payload.get('conversationId'))
    if not conv or (args.get('conversation_id') and panel_conversation_id(args['conversation_id']) != conv):
        return
    workdir = path_normkey(args.get('workdir'))
    lane = str(args.get('lane') or '')
    task_id = str(args.get('task_id') or '')
    prompt_hash = _prompt_digest(args.get('task'))
    if not workdir or not prompt_hash:
        return

    now = time.time()
    with _links_tx(shared_state) as db:
        db.execute('DELETE FROM pending_dispatches WHERE created_at < ?', (now - 1800,))
        db.execute(
            'INSERT INTO pending_dispatches '
            '(conversation_id, conversation_title, workdir, lane, task_id, prompt_hash, created_at) '
            'VALUES (?, ?, ?, ?, ?, ?, ?)',
            (conv, '', workdir, lane, task_id, prompt_hash, now),
        )


def link_submitted_run(shared_state: Path, req: dict, prompt_text: str, *, explicit_conversation_id: str | None = '') -> str:
    """Persist one exact run binding, preserving any existing owner of an idempotent run."""
    if explicit_conversation_id is None:
        return ''
    run_dir = str(Path(req['run_dir']).resolve())
    run_id = str(req.get('run_id') or '')
    workdir = path_normkey(req.get('workdir'))
    if not run_id or not workdir:
        return ''
    # An idempotent submit can reuse an existing run_dir but still carry the
    # fresh candidate's ID. Do not consume hook attribution for that candidate.
    request_file = Path(run_dir) / 'request.json'
    try:
        stored = safe_read_json(request_file) if request_file.resolve() == request_file else None
    except (OSError, ValueError, RuntimeError):
        return ''
    if (not isinstance(stored, dict) or stored.get('run_id') != run_id
            or path_normkey(stored.get('workdir')) != workdir):
        return ''
    lane = str(req.get('lane') or '')
    task_id = str(req.get('task_id') or '')
    p_hash = _prompt_digest(prompt_text)
    now = time.time()

    with _links_tx(shared_state) as db:
        existing = db.execute(
            'SELECT run_id, workdir, conversation_id FROM run_links WHERE run_dir=?', (run_dir,),
        ).fetchone()
        if existing:
            return (str(existing['conversation_id'])
                    if existing['run_id'] == run_id and existing['workdir'] == workdir else '')

        conv = panel_conversation_id(explicit_conversation_id)
        if not conv and p_hash:
            rows = db.execute(
                'SELECT id, conversation_id FROM pending_dispatches '
                'WHERE created_at >= ? AND workdir=? AND lane=? AND task_id=? AND prompt_hash=? LIMIT 2',
                (now - 60, workdir, lane, task_id, p_hash),
            ).fetchall()
            if len(rows) == 1:
                conv = rows[0]['conversation_id']
                db.execute('DELETE FROM pending_dispatches WHERE id=?', (rows[0]['id'],))

        if conv:
            db.execute('INSERT INTO run_links VALUES (?, ?, ?, ?, ?, ?)',
                       (run_dir, run_id, conv, '', workdir, float(req.get('created_at') or now)))
        return conv


@dataclass(frozen=True)
class PanelRun:
    path: Path
    request: dict
    result: dict
    conversation: str
    workdir: str
    thread_id: str

    @property
    def group(self) -> tuple[str, str, str]:
        return self.conversation, self.workdir, self.thread_id.casefold() or path_normkey(str(self.path))


def _within_workdir(workdir: str, root: str) -> bool:
    return not root or bool(workdir and Path(workdir).is_relative_to(Path(root)))


def _load_panel_runs(shared_state: Path, *, conversation: str = '', workdir: str = '') -> list[PanelRun]:
    """Join stored links to exact runner receipts without opening out-of-scope transcripts."""
    root = (Path(shared_state) / 'runs').absolute()
    links = {}
    try:
        with _links_ro(shared_state) as db:
            if db is not None:
                rows = (db.execute('SELECT * FROM run_links WHERE conversation_id=?', (conversation,))
                        if conversation else db.execute('SELECT * FROM run_links'))
                for row in rows:
                    linked_conv = panel_conversation_id(row['conversation_id'])
                    if row['run_id'] and row['workdir'] and linked_conv:
                        links[path_normkey(row['run_dir'])] = (str(row['run_id']), path_normkey(row['workdir']), linked_conv)
    except (ValueError, OSError, RuntimeError, sqlite3.Error):
        pass
    try:
        candidates = (Path(path) for path in links) if conversation else root.iterdir()
        found = []
        for path in candidates:
            try:
                if path.parent != root:
                    continue
                path = plain_directory(path)
                req_file, res_file = path / 'request.json', path / 'result.json'
                if any(not f.is_file() or f.resolve() != f for f in (req_file, res_file)):
                    continue
                req = safe_read_json(req_file)
                if not isinstance(req, dict):
                    continue
                actual_workdir = path_normkey(req.get('workdir'))
                if not actual_workdir or not _within_workdir(actual_workdir, workdir):
                    continue
                res = safe_read_json(res_file)
                if not isinstance(res, dict):
                    continue
                run_id = req.get('run_id')
                if (not isinstance(run_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', run_id)
                        or res.get('run_id') != run_id
                        or path_normkey(req.get('run_dir')) != path_normkey(str(path))
                        or ('run_dir' in res and path_normkey(res['run_dir']) != path_normkey(str(path)))):
                    continue
                link = links.get(path_normkey(str(path)))
                owner = link[2] if link and link[:2] == (run_id, actual_workdir) else ''
                if conversation and owner != conversation:
                    continue
                tid = res.get('thread_id') or req.get('resume') or ''
                if not isinstance(tid, str) or not VALID_THREAD_ID.fullmatch(tid):
                    tid = ''
                found.append(PanelRun(path, req, res, owner, actual_workdir, tid))
            except (ValueError, OSError, RuntimeError):
                continue
        return found
    except OSError:
        return []


def panel_selection(shared_state: Path, *, scope='current', conversation_id='', workdir=None,
                    run_dir=None, thread_id=None):
    """Select a verified run and its own group, never an arbitrary thread or sibling run."""
    conversation = panel_conversation_id(conversation_id)
    scoped = scope != 'all'
    if scoped and not conversation:
        raise ValueError('explicit conversation required for current scope')
    workspace = path_normkey(workdir)
    records = _load_panel_runs(shared_state, conversation=conversation if scoped else '', workdir=workspace)
    tid = (thread_id or '').strip()
    locator = path_normkey(run_dir)
    if not (locator or tid):
        raise ValueError('detail requires an exact run_dir or thread_id')
    matches = [row for row in records if (not locator or path_normkey(str(row.path)) == locator)
               and (not tid or row.thread_id.casefold() == tid.casefold())]
    if not matches or len({row.group for row in matches}) != 1:
        raise ValueError('no uniquely matching run in this panel scope')
    selected = max(matches, key=lambda row: to_epoch_seconds(row.request.get('created_at')) or 0)
    related = [row for row in records if row.group == selected.group]
    related.sort(key=lambda row: to_epoch_seconds(row.request.get('created_at')) or 0)
    return selected, related, records


def panel_followup_target(shared_state: Path, **fields) -> PanelRun:
    """A physical thread cannot safely be followed up on behalf of two groups."""
    selected, _, _ = panel_selection(shared_state, **fields)
    tid = selected.thread_id.casefold()
    if not tid or not selected.result.get('thread_id'):
        raise ValueError('selected run has no confirmed Codex thread yet')
    if any(row.thread_id.casefold() == tid and row.group != selected.group
           for row in _load_panel_runs(shared_state)):
        raise ValueError('this Codex thread spans multiple panel scopes; choose a dedicated thread')
    return selected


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


def _desktop_sandbox(raw: str, workdir: str) -> str:
    try:
        policy = json.loads(raw)
    except (TypeError, ValueError):
        return ''
    if not isinstance(policy, dict):
        return ''
    # Codex Desktop 0.173+ persists the effective read-only policy as
    # a managed profile. Accept the exact restricted shape only; opaque
    # grants, additional write paths, and network access still fail closed.
    if policy == {
        'type': 'managed',
        'file_system': {'type': 'restricted', 'entries': [
            {'path': {'type': 'special', 'value': {'kind': 'root'}}, 'access': 'read'},
        ]},
        'network': 'restricted',
    }:
        return 'read-only'
    known = {'type', 'network_access', 'networkAccess', 'writable_roots', 'writableRoots',
             'exclude_tmpdir_env_var', 'excludeTmpdirEnvVar', 'exclude_slash_tmp', 'excludeSlashTmp'}
    if policy.keys() - known or any(policy.get(key, False) is not False for key in ('network_access', 'networkAccess')):
        return ''
    # Worktree, mode, and the absence of broader roots/network must be known.
    # Opaque future SDK permissions are not treated as equivalent.
    root = path_normkey(workdir)
    for key in ('writable_roots', 'writableRoots'):
        paths = policy.get(key, [])
        if not isinstance(paths, list) or any(not isinstance(path, str) or
                not Path(path).is_absolute() or not _within_workdir(path_normkey(path), root) for path in paths):
            return ''
    return {'read-only': 'read-only', 'readOnly': 'read-only',
            'workspace-write': 'workspace-write', 'workspaceWrite': 'workspace-write'}.get(str(policy.get('type')), '')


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
            columns = {column['name'] for column in conn.execute('PRAGMA table_info(threads)')}
            policy_column = 'sandbox_policy' if 'sandbox_policy' in columns else 'NULL AS sandbox_policy'
            archived_column = 'archived' if 'archived' in columns else '0 AS archived'
            rows = conn.execute(
                f'''SELECT id, rollout_path, updated_at, updated_at_ms, created_at, created_at_ms,
                           cwd, name, title, model, reasoning_effort, tokens_used, project_id, git_branch, {policy_column}, {archived_column}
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
                    'sandbox': _desktop_sandbox(row['sandbox_policy'], row['cwd']),
                    'archived': bool(row['archived']),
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
    lines = tail_lines(events_path, max_bytes=393286) if events_path.is_file() and events_path.resolve() == events_path else []
    prompt_raw = _read_owned_text(run_dir, 'prompt.md', max_bytes=16384)
    user_prompt = clean_delegation_prompt(prompt_raw)
    last_msg = str((res or {}).get('final_message') or '')
    if not last_msg:
        last_msg = _read_owned_text(run_dir, 'last-message.md', max_bytes=24576).strip()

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

    diff_stat = (res or {}).get('diff_stat')
    if isinstance(diff_stat, dict) and diff_stat.get('source') == 'git_snapshots':
        # Git snapshots report paths relative to the Git top-level, which may
        # differ from the delegated workdir. Don't guess the base if it's missing.
        base = normalize_fs_path(diff_stat.get('path_base'))
    else:
        base = normalize_fs_path(run_meta.get('workdir'))
    changed_files = []
    for name in run_meta.get('changed_files') or ():
        if not isinstance(name, str) or not name.strip():
            continue
        path = Path(name)
        uri = ''
        if base and Path(base).is_absolute() and '..' not in path.parts:
            try:
                root = Path(base).resolve()
                candidate = (root / path).resolve()
                if candidate.is_relative_to(root):
                    uri = file_uri(str(candidate))
            except (OSError, ValueError, RuntimeError):
                pass
        changed_files.append({'path': name, 'uri': uri})

    return {
        'id': run_meta['run_id'], 'run_id': run_meta['run_id'],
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
    out['queued_count'] = _lookup_queued_counts(chome, [thread_id]).get(thread_id, 0)
    meta = _lookup_codex_metadata_by_threads(chome, [thread_id]).get(thread_id)
    if meta:
        desktop_ts = float(meta.get('updated_at') or 0)
        out['desktop_updated_at'] = desktop_ts
        out['desktop_synced_ahead'] = desktop_ts > baseline_updated_at + 2
    return redact(out, additional=True)


# ---------------------------------------------------------------------------
# Subagent Snapshot & Detail Aggregators (Subagents ONLY, zero unrelated desktop chats)
# ---------------------------------------------------------------------------

def _review_row(record: PanelRun, status: str, *, file_limit: int = 25) -> dict:
    """A receipt projection, with no model text, command arguments, or log output."""
    req, res = record.request, record.result
    verification = res.get('verification')
    verification = verification if isinstance(verification, dict) else {}
    checks = verification.get('checks')
    checks = checks if isinstance(checks, list) else []
    files = verification.get('required_files')
    files = files if isinstance(files, list) else []
    counts = dict.fromkeys(('passed', 'failed', 'not_run'), 0)
    for check in checks:
        if isinstance(check, dict) and isinstance(check.get('status'), str) and check['status'] in counts:
            if check['status'] != 'passed' or (type(check.get('exit_code')) is int and check['exit_code'] == 0):
                counts[check['status']] += 1
    ver = verification.get('status')
    if ver not in ('passed', 'failed', 'not_configured', 'not_run', 'running', 'timeout', 'cancelled'):
        ver = 'unknown'
    if ver == 'passed':
        checks_passed = bool(checks) and counts['passed'] == len(checks)
        files_passed = bool(files) and all(isinstance(file, dict) and file.get('status') == 'passed' for file in files)
        schema_passed = req.get('structured_output') is True and bool(verification.get('scope'))
        if not (checks_passed or files_passed or schema_passed) or (
                (checks and not checks_passed) or (files and not files_passed)):
            ver = 'unknown'

    execution = res.get('execution')
    execution = execution.get('status') if isinstance(execution, dict) else None
    if execution not in ('queued', 'running', 'completed', 'failed', 'interrupted', 'thread_busy', 'status_unknown'):
        execution = status if status in ('queued', 'running', 'lost', 'status_unknown') else 'unknown'
    if status == 'lost' and execution in ('running', 'queued'):
        execution = 'lost'
    files_changed = res.get('changed_files')
    relative = []
    if isinstance(files_changed, list):
        for raw in files_changed[:file_limit]:
            if not isinstance(raw, str) or not raw or len(raw) > 256 or any(ord(c) < 32 for c in raw):
                continue
            clean = raw.replace('\\', '/')
            if clean.startswith('/') or ':' in clean or '..' in clean.split('/'):
                continue
            relative.append(clean)
    return {
        'run_id': res['run_id'], 'lane': short_text(req.get('lane'), 64),
        'execution_status': execution, 'verification_status': ver, 'checks': counts,
        'changed_files': relative,
        'pending_reconciliation': res.get('pending_reconciliation') is True,
    }


def _panel_bytes(row: dict) -> int:
    return len(json.dumps(redact(row, additional=True), ensure_ascii=False).encode()) + 2


def _review_projection(scope: str, owner: str, rows: list[dict]) -> dict:
    projection = {
        'schema_version': 1, 'scope': scope, 'binding': 'bound' if owner else 'unbound',
        'runs': rows,
    }
    projection = redact(projection, additional=True)
    encoded = json.dumps([owner, projection], sort_keys=True, ensure_ascii=False).encode()
    return {**projection, 'revision': hashlib.sha256(encoded).hexdigest()[:24]}


def _read_single_run(
    record: PanelRun,
    codex_home: Path,
    *,
    ticket_info: dict | None = None,
    codex_meta: dict | None = None,
) -> dict:
    run_dir, req, res = record.path, record.request, record.result
    progress_path = run_dir / 'progress.json'
    prog = safe_read_json(progress_path, {}) if progress_path.resolve() == progress_path else {}
    if not isinstance(prog, dict):
        prog = {}

    status = str(res.get('status') or 'unknown')
    if status not in TERMINAL:
        if ticket_info and not ticket_info.get('alive', True):
            status = 'lost'
        elif res.get('worker_pid'):
            from .cli import worker_alive
            from .processes import process_birth
            alive = worker_alive(res['worker_pid'])
            if alive and res.get('worker_birth'):
                try:
                    alive = process_birth(res['worker_pid']) == res['worker_birth']
                except OSError:
                    alive = None
            if alive is False:
                status = 'lost'

    created_at = to_epoch_seconds(req.get('created_at')) or run_dir.stat().st_mtime
    duration_s = res.get('duration_s') if type(res.get('duration_s')) in (float, int) else 0
    if status not in TERMINAL:
        duration_s = round(max(0.0, time.time() - created_at), 1)
    thread_id = record.thread_id
    merged_prog = res.get('progress') if isinstance(res.get('progress'), dict) else {}
    phase = short_text(str(prog.get('phase') or merged_prog.get('phase') or status), 80)
    recent_action = short_text(str(prog.get('recent_action') or merged_prog.get('recent_action') or prog.get('detail') or ''), 160)
    reported_count = prog.get('completed_tool_count') or merged_prog.get('completed_tool_count')
    tool_count = reported_count if type(reported_count) is int else 0

    prompt_head = _read_owned_text(run_dir, 'prompt.md', max_bytes=2048)
    metadata = codex_meta or {}
    display_title = extract_single_line_title(prompt_head, codex_name=metadata.get('name') or '', fallback_id=res['run_id'])
    last_msg = str(res.get('final_message') or '') or _read_owned_text(run_dir, 'last-message.md', max_bytes=1200)
    ephemeral = bool(req.get('ephemeral'))
    active = status not in TERMINAL and status in {'queued', 'running'}
    lock_state = writer_lock_status(codex_home, thread_id) if thread_id else 'unknown'
    updated_at = to_epoch_seconds(prog.get('updated_at')) or created_at + float(duration_s)

    return {
        'run_id': res['run_id'], 'run_dir': str(run_dir), 'display_title': display_title,
        'prompt_title': extract_single_line_title(prompt_head, fallback_id=res['run_id']),
        'status': status, 'active': active,
        'queued': bool(ticket_info and not ticket_info.get('active')),
        'cancel_requested': active and (run_dir / 'cancel.request').is_file(),
        'phase': phase, 'recent_action': recent_action, 'completed_tool_count': tool_count,
        'dot_state': 'running' if active else 'none', 'dot_hint': '',
        'thread_id': thread_id, 'lane': short_text(req.get('lane'), 64), 'workdir': record.workdir,
        'backend': str(req.get('backend') or 'cli'), 'model': str(req.get('model') or metadata.get('model') or ''),
        'effort': str(req.get('effort') or metadata.get('reasoning_effort') or ''),
        'sandbox': str(req.get('sandbox') or ''),
        'ephemeral': ephemeral, 'desktop_synced': bool(metadata) and not bool(metadata.get('archived')), 'desktop_synced_ahead': False,
        'project_id': str(res.get('codex_project_id') or metadata.get('project_id') or ''),
        'project_name': str(metadata.get('project_name') or ''), 'git_branch': str(metadata.get('git_branch') or ''),
        'writer_lock': lock_state, 'queued_count': 0, 'run_count': 1,
        'conversation_id': record.conversation,
        'conversation_ids': [record.conversation] if record.conversation else [],
        'conversation_title': '', 'created_at': created_at, 'updated_at': updated_at,
        'duration_s': float(duration_s), 'last_message_preview': short_text(last_msg, 220),
        'changed_files': (res['changed_files'][:50] if isinstance(res.get('changed_files'), list) else []),
        'errors': (res['errors'][:10] if isinstance(res.get('errors'), list) else []),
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
    """List explicit local scope and project short, exact per-run evidence."""
    chome = codex_home or codex_home_dir()
    effective_scope = 'all' if scope == 'all' else 'current'
    conversation = panel_conversation_id(conversation_id)
    workspace = path_normkey(workdir)
    records = (_load_panel_runs(shared_state, conversation=conversation if effective_scope == 'current' else '',
                                workdir=workspace) if effective_scope == 'all' or conversation else [])
    owner = conversation if conversation and any(row.conversation == conversation for row in records) else ''

    tickets = {}
    if records:
        try:
            with read_state(shared_state) as db:
                if db is not None and 'tickets' in dispatch_tables(db):
                    allowed_run_ids = {row.result['run_id'] for row in records}
                    for row in db.execute('SELECT * FROM tickets'):
                        if row['run'] in allowed_run_ids:
                            tickets[row['run']] = {'active': bool(row['active']), 'alive': ticket_alive(row)}
        except sqlite3.Error:
            pass

    # Only an explicit unfiltered all view may show actual Desktop-only history.
    # In a shared thread the source of a Desktop-only message cannot be assigned to one AG conversation.
    desktop = {}
    if effective_scope == 'all' and not workspace:
        groups_by_thread = {}
        for row in records:
            if row.thread_id:
                groups_by_thread.setdefault(row.thread_id, set()).add(row.group)
        desktop = _lookup_codex_metadata_by_threads(chome, [tid for tid, groups in groups_by_thread.items()
                                                            if len(groups) == 1])
    counts_by_thread = _lookup_queued_counts(chome, list(desktop))
    groups: dict[tuple[str, str, str], list[tuple[dict, PanelRun]]] = {}
    order = lambda row: to_epoch_seconds(row.request.get('created_at')) or 0
    for row in sorted(records, key=order, reverse=True)[:max(limit * 8, 250)]:
        metadata = desktop.get(row.thread_id) or {}
        if path_normkey(metadata.get('cwd')) != row.workdir:
            metadata = {}
        meta = _read_single_run(row, chome, ticket_info=tickets.get(row.result['run_id']), codex_meta=metadata)
        groups.setdefault(row.group, []).append((meta, row))

    sessions = []
    for members in groups.values():
        members.sort(key=lambda pair: (pair[0]['active'], pair[0]['updated_at']), reverse=True)
        rep = dict(members[0][0])
        rep['run_count'] = len(members)
        rep['created_at'] = min(meta['created_at'] for meta, _ in members)
        rep['queued_count'] = sum(meta['queued'] for meta, _ in members)
        desktop_meta = desktop.get(rep['thread_id']) or {}
        streaming = False
        if rep['desktop_synced']:
            rep['queued_count'] += counts_by_thread.get(rep['thread_id'], 0)
            if float(desktop_meta.get('updated_at') or 0) > rep['updated_at'] + 2:
                tail = _peek_rollout_tail(desktop_meta.get('rollout_path'))
                tail_ts = float(tail.get('latest_ts') or 0)
                if tail_ts > rep['updated_at'] + 2:
                    rep['desktop_synced_ahead'] = True
                    rep['desktop_updated_at'] = tail_ts
                    streaming = bool(tail.get('is_actively_streaming'))
        rep['desktop_active'] = streaming
        rep['dot_state'], rep['dot_hint'] = _compute_session_dot(rep, streaming_desktop=streaming)
        sessions.append((rep, members))

    wanted = search.strip().casefold()
    matching = [(rep, members) for rep, members in sessions if not wanted or wanted in
                ' '.join(str(rep[key]) for key in ('display_title', 'thread_id', 'run_id', 'lane',
                                                  'workdir', 'last_message_preview', 'status')).casefold()]
    matching.sort(key=lambda pair: (not pair[0]['active'], -pair[0]['updated_at']))
    shown, review, older = [], [], []
    budget = 61 * 1024  # Leave room for the snapshot header and structured envelope.
    for rep, members in matching[:limit]:
        summary = {key: value for key, value in rep.items()
                   if key not in {'changed_files', 'errors', 'last_message_preview', 'prompt_title'}}
        proof = _review_row(members[0][1], rep['status'], file_limit=5)
        size = _panel_bytes(summary) + _panel_bytes(proof)
        if size > budget:
            break
        budget -= size
        shown.append(summary)
        review.append(proof)
        older.extend(members[1:])
    # Keep head receipts ahead of older attempts without bloating the first response.
    for meta, row in older[:max(0, max(limit, 40) - len(review))]:
        proof = _review_row(row, meta['status'], file_limit=5)
        size = _panel_bytes(proof)
        if size > budget:
            break
        budget -= size
        review.append(proof)
    snapshot = {
        'generated_at': time.time(), 'scope': effective_scope,
        'active_conversation_id': owner, 'active_conversation_title': '',
        'active_conversation_source': 'explicit' if owner else 'none', 'known_conversations': [],
        'desktop_sync_available': bool(desktop),
        'counts': {
            'active_runs': sum(row['active'] for row in shown),
            'current_subagents': sum(rep['conversation_id'] == owner for rep, _ in sessions) if owner else 0,
            'all_subagents': len(sessions) if effective_scope == 'all' else 0,
            'visible_subagents': len(shown),
            'desktop_synced': sum(row['desktop_synced'] for row in shown),
        },
        'has_more': len(matching) > len(shown) or len(records) > max(limit * 8, 250),
        'runs': shown, 'review': _review_projection(effective_scope, owner, review[:max(limit, 40)]),
    }
    return redact(snapshot, additional=True)


def read_session_detail(
    shared_state: Path,
    *,
    codex_home: Path | None = None,
    scope: str = 'current',
    conversation_id: str = '',
    workdir: str | None = None,
    run_dir: str | None = None,
    thread_id: str | None = None,
) -> dict:
    """Return the exact selected run and only its own attempt history."""
    selected, related, records = panel_selection(
        shared_state, scope=scope, conversation_id=conversation_id, workdir=workdir,
        run_dir=run_dir, thread_id=thread_id,
    )
    chome = codex_home or codex_home_dir()
    tid = selected.thread_id
    # Desktop-only messages have no AG owner. Do not read them in a scoped view
    # or when the physical thread maps to more than one logical group.
    desktop_meta = {}
    thread_shared = any(row.thread_id.casefold() == tid.casefold() and row.group != selected.group
                        for row in records) if tid else False
    if scope == 'all' and not workdir and tid and not thread_shared:
        candidate = _lookup_codex_metadata_by_threads(chome, [tid]).get(tid) or {}
        if path_normkey(candidate.get('cwd')) == selected.workdir:
            desktop_meta = candidate

    run = _read_single_run(selected, chome, codex_meta=desktop_meta)
    turns = []
    seen_turns = set()
    for row in related:
        row_meta = run if row.path == selected.path else _read_single_run(row, chome, codex_meta=desktop_meta)
        turns.append(_parse_runner_events_turn(row.path, row_meta, row.result))
        if row.result.get('turn_id'):
            seen_turns.add(row.result['turn_id'])
    if desktop_meta:
        for turn in _parse_rollout_history(desktop_meta.get('rollout_path')):
            turn_id = turn.get('turn_id')
            if (not turn_id or turn_id in seen_turns or turn.get('trigger') == 'exec'
                    or not (turn.get('trigger') or turn.get('user_prompt'))):
                continue
            turns.append({
                'id': f'rollout:{turn_id}', 'source': 'desktop',
                'trigger': turn.get('trigger') or 'composer', 'lane': '',
                'status': ('cancelled' if turn.get('aborted') else 'ok' if turn.get('completed') else 'incomplete'),
                'active': False, 'user_prompt': clip_text(turn.get('user_prompt'), 12000),
                'prompt_timestamp': turn.get('started_at'), 'steps': (turn.get('steps') or [])[-60:],
                'reasoning': '', 'assistant_reply': clip_text(turn.get('assistant_reply'), 16000),
                'reply_timestamp': turn.get('completed_at') or turn.get('started_at'),
                'changed_files': [], 'verification': None, 'errors': (turn.get('errors') or [])[:8],
            })
    turns.sort(key=lambda turn: float(turn.get('prompt_timestamp') or 0))
    selected_turn = next(turn for turn in turns if turn.get('run_id') == selected.result['run_id'])
    queued_items = read_queued_messages(chome, tid) if desktop_meta else []
    run['queued_count'] = len(queued_items)
    if thread_shared:
        run['followup_blocker'] = 'shared_thread'
    elif not tid or not selected.result.get('thread_id'):
        run['followup_blocker'] = 'thread_unknown'
    elif run['sandbox'] not in {'read-only', 'workspace-write'}:
        run['followup_blocker'] = 'permissions_unknown'
    run['run_count'] = len(related)
    run['total_turns'] = len(turns)
    if desktop_meta and turns:
        last = turns[-1]
        last_time = float(last.get('reply_timestamp') or last.get('prompt_timestamp') or 0)
        run['desktop_synced_ahead'] = last.get('source') == 'desktop' and last_time > run['updated_at'] + 2
    run['dot_state'], run['dot_hint'] = _compute_session_dot(run)

    return redact({
        'generated_at': time.time(), 'run': run, 'turns': turns, 'queued_items': queued_items,
        'children': desktop_meta.get('children') or [],
        'changed_files': selected_turn['changed_files'],
        'diff_stat': selected.result.get('diff_stat'),
        'verification': selected_turn['verification'],
        'resume_command': f'codex exec resume {tid}' if tid and scope == 'all' and not workdir and not thread_shared else '',
        'review': _review_projection(scope, selected.conversation, [_review_row(selected, run['status'])]),
    }, additional=True)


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
    """Plain-text fallback keeps runner execution separate from checks."""
    rows = snapshot.get('runs') or []
    view = '全部子任务' if snapshot.get('scope') == 'all' else '当前会话'
    if view == '当前会话' and not snapshot.get('active_conversation_id'):
        return 'Codex 子任务：尚未绑定当前会话。可在面板里手动查看全部。'
    lines = [f'Codex 子任务 [{view}] · {len(rows)} 项']
    receipts = {row['run_id']: row for row in (snapshot.get('review') or {}).get('runs', [])}
    labels = {'passed': '已配置检查通过', 'failed': '检查失败', 'not_configured': '未配置验收',
              'not_run': '验收未运行', 'running': '验收进行中', 'timeout': '验收超时', 'cancelled': '验收取消'}
    for row in rows[:12]:
        receipt = receipts.get(row['run_id'], {})
        verification = labels.get(receipt.get('verification_status'), '验收未知')
        lines.append(f"- {row['status']} · {verification} · {row.get('display_title', '')}")
    return '\n'.join(lines)


def list_desktop_threads_for_workdir(
    codex_home: Path,
    workdir: str | None = None,
    *,
    limit: int = 20,
) -> list[dict]:
    """Read-only enumeration of Codex Desktop threads filtered to a project workdir."""
    db_path = codex_home / 'state_5.sqlite'
    if not db_path.is_file():
        return []
    target_key = path_normkey(workdir) if workdir else ''
    results: list[dict] = []
    try:
        with closing(_open_codex_sqlite_ro(db_path)) as conn:
            existing = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if 'threads' not in existing:
                return []
            cols = {r[1] for r in conn.execute('PRAGMA table_info(threads)')}
            has_source = 'source' in cols
            has_archived = 'archived' in cols
            extra_cols = (', source' if has_source else '') + (', archived' if has_archived else '')
            rows = conn.execute(
                f'''SELECT id, rollout_path, updated_at, updated_at_ms, created_at, created_at_ms,
                          cwd, name, title, model, reasoning_effort, project_id, git_branch{extra_cols}
                   FROM threads ORDER BY COALESCE(updated_at_ms, updated_at, 0) DESC LIMIT ?''',
                (max(1, min(int(limit or 20) * 6, 500)),),
            ).fetchall()
            for row in rows:
                if has_source and str(row['source'] or '').strip().startswith('{"subagent":'):
                    continue
                if has_archived and row['archived']:
                    continue
                cwd = normalize_fs_path(row['cwd'])
                if target_key and path_normkey(cwd) != target_key:
                    continue
                tid = str(row['id'] or '')
                if not tid:
                    continue
                results.append({
                    'thread_id': tid,
                    'workdir': cwd,
                    'title': short_text(str(row['name'] or row['title'] or ''), 120),
                    'model': str(row['model'] or ''),
                    'reasoning_effort': str(row['reasoning_effort'] or ''),
                    'project_id': str(row['project_id'] or ''),
                    'git_branch': str(row['git_branch'] or ''),
                    'updated_at': to_epoch_seconds(row['updated_at_ms']) or to_epoch_seconds(row['updated_at']) or 0.0,
                    'source': 'codex-desktop',
                    'writer_lock': writer_lock_status(codex_home, tid),
                })
                if len(results) >= limit:
                    break
    except sqlite3.Error:
        return []
    return results


def read_codex_session_transcript(
    shared_state: Path,
    *,
    codex_home: Path | None = None,
    thread_id: str = '',
    run_dir: str = '',
    workdir: str | None = None,
    max_turns: int = 30,
    include_tool_calls: bool = False,
) -> dict:
    """Read-only Codex session transcript reader across subagent runs and Codex Desktop rollouts."""
    chome = codex_home or codex_home_dir()
    tid = str(thread_id or '').strip()
    if tid and not VALID_THREAD_ID.fullmatch(tid):
        raise ValueError('invalid thread_id format')
    target_workdir = path_normkey(workdir) if workdir else ''

    runs = _load_panel_runs(shared_state, workdir=target_workdir)
    matched_runs: list[PanelRun] = []
    if run_dir:
        resolved_run = str(Path(run_dir).expanduser().resolve())
        matched_runs = [r for r in runs if str(r.path) == resolved_run]
        if matched_runs and not tid:
            tid = matched_runs[0].thread_id
    if not matched_runs and tid:
        matched_runs = [r for r in runs if r.thread_id.casefold() == tid.casefold()]

    desktop_meta: dict = {}
    if tid:
        desktop_meta = _lookup_codex_metadata_by_threads(chome, [tid]).get(tid) or {}
        if target_workdir and desktop_meta and path_normkey(desktop_meta.get('cwd')) != target_workdir:
            raise ValueError('thread_id does not belong to the specified workdir')

    if not matched_runs and not desktop_meta:
        raise ValueError('Codex session not found for the given thread_id or run_dir')

    turns: list[dict] = []
    seen_turns: set[str] = set()
    changed_files: list[str] = []
    session_workdir = desktop_meta.get('cwd') or (matched_runs[0].workdir if matched_runs else '')
    session_status = 'unknown'

    for row in sorted(matched_runs, key=lambda r: to_epoch_seconds(r.request.get('created_at')) or 0.0):
        meta = _read_single_run(row, chome, codex_meta=desktop_meta)
        parsed = _parse_runner_events_turn(row.path, meta, row.result)
        session_status = meta.get('status') or session_status
        for cf in (row.result.get('changed_files') or []):
            if isinstance(cf, str) and cf not in changed_files:
                changed_files.append(cf)
        if row.result.get('turn_id'):
            seen_turns.add(str(row.result['turn_id']))
        turn_entry = {
            'turn_id': str(row.result.get('turn_id') or parsed.get('run_id') or ''),
            'source': 'subagent',
            'status': parsed.get('status') or 'unknown',
            'user_prompt': parsed.get('user_prompt') or '',
            'assistant_reply': parsed.get('assistant_reply') or '',
            'timestamp': parsed.get('reply_timestamp') or parsed.get('prompt_timestamp'),
        }
        if include_tool_calls:
            turn_entry['steps'] = parsed.get('steps') or []
        turns.append(turn_entry)

    rollout_path = desktop_meta.get('rollout_path') if desktop_meta else None
    if rollout_path is None and tid:
        sessions_root = chome / 'sessions'
        if sessions_root.is_dir():
            matches = sorted(sessions_root.rglob(f'*{tid}*.jsonl'))
            if matches:
                rollout_path = matches[-1]
    if rollout_path:
        for turn in _parse_rollout_history(rollout_path):
            turn_id = str(turn.get('turn_id') or '')
            if turn_id and turn_id in seen_turns:
                continue
            if not (turn.get('user_prompt') or turn.get('assistant_reply')):
                continue
            status_val = 'cancelled' if turn.get('aborted') else ('ok' if turn.get('completed') else 'incomplete')
            if not matched_runs:
                session_status = status_val
            entry = {
                'turn_id': turn_id,
                'source': 'desktop' if turn.get('trigger') != 'exec' else 'exec',
                'status': status_val,
                'user_prompt': clip_text(turn.get('user_prompt'), 12000),
                'assistant_reply': clip_text(turn.get('assistant_reply'), 16000),
                'timestamp': turn.get('completed_at') or turn.get('started_at'),
            }
            if include_tool_calls:
                entry['steps'] = (turn.get('steps') or [])[-40:]
            turns.append(entry)

    turns.sort(key=lambda item: float(item.get('timestamp') or 0.0))
    bounded = turns[-max(1, min(int(max_turns or 30), 100)):]
    return redact({
        'thread_id': tid,
        'run_dir': str(matched_runs[-1].path) if matched_runs else '',
        'workdir': session_workdir,
        'title': desktop_meta.get('name') or desktop_meta.get('title') or (matched_runs[-1].request.get('lane') if matched_runs else ''),
        'model': desktop_meta.get('model') or (matched_runs[-1].request.get('model') if matched_runs else ''),
        'status': session_status,
        'desktop_synced': bool(desktop_meta),
        'writer_lock': writer_lock_status(chome, tid) if tid else 'unknown',
        'changed_files': changed_files[:100],
        'total_turns': len(turns),
        'turns': bounded,
    }, additional=True)

