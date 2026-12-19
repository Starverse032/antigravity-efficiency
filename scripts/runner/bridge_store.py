"""Shared cross-harness SQLite bridge store for Antigravity <-> Codex."""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import sqlite3
import time
from typing import Any
from urllib.parse import unquote, urlparse
import uuid

SCHEMA_VERSION = 1
DATABASE_NAME = "bridge-v1.sqlite3"
DEFAULT_HEARTBEAT_TTL_S = 12.0


def bridge_dir(explicit: str | Path | None = None) -> Path:
    raw = explicit or os.environ.get("AGENT_BRIDGE_DIR") or (Path.home() / ".agent-bridge")
    return Path(raw).expanduser().resolve()


def normalize_workspace_key(raw: str | Path | None) -> str:
    if raw is None:
        return ""
    text = str(raw).strip()
    if not text:
        return ""
    if text.lower().startswith("file://"):
        parsed = urlparse(text)
        path_part = unquote(parsed.path or "")
        if os.name == "nt" and len(path_part) >= 3 and path_part[0] == "/" and path_part[2] == ":":
            path_part = path_part[1:]
        text = path_part
    try:
        resolved = Path(text).expanduser().resolve(strict=False)
        norm = os.path.normcase(os.path.normpath(str(resolved)))
    except (OSError, ValueError):
        norm = os.path.normcase(os.path.normpath(text))
    if len(norm) > 1 and norm.endswith((os.sep, "/")):
        if not (os.name == "nt" and len(norm) == 3 and norm[1] == ":"):
            norm = norm.rstrip("\\/")
    return norm


def _connect(db_path: Path, *, readonly: bool = False) -> sqlite3.Connection:
    if readonly:
        conn = sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True, timeout=5.0)
    else:
        conn = sqlite3.connect(db_path, timeout=5.0, isolation_level=None)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
    conn.row_factory = sqlite3.Row
    return conn


def _init_schema(conn: sqlite3.Connection) -> None:
    statements = (
        """CREATE TABLE IF NOT EXISTS projects (
            workspace_key TEXT PRIMARY KEY,
            workdir TEXT NOT NULL,
            name TEXT NOT NULL,
            antigravity_project_id TEXT DEFAULT '',
            codex_project_id TEXT DEFAULT '',
            updated_at REAL NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS sessions (
            session_uid TEXT PRIMARY KEY,
            host TEXT NOT NULL,
            session_id TEXT NOT NULL,
            parent_host TEXT DEFAULT '',
            parent_session_id TEXT DEFAULT '',
            workspace_key TEXT NOT NULL,
            workdir TEXT NOT NULL,
            lane TEXT DEFAULT '',
            title TEXT DEFAULT '',
            status TEXT DEFAULT '',
            backend TEXT DEFAULT '',
            run_dir TEXT DEFAULT '',
            model TEXT DEFAULT '',
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        )""",
        "CREATE INDEX IF NOT EXISTS idx_sessions_host_sid ON sessions(host, session_id)",
        "CREATE INDEX IF NOT EXISTS idx_sessions_workspace ON sessions(workspace_key, updated_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_sessions_parent ON sessions(parent_host, parent_session_id, updated_at DESC)",
        """CREATE TABLE IF NOT EXISTS bridge_jobs (
            job_id TEXT PRIMARY KEY,
            target_host TEXT NOT NULL,
            action TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            status TEXT NOT NULL,
            result_json TEXT DEFAULT '',
            error TEXT DEFAULT '',
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        )""",
        "CREATE INDEX IF NOT EXISTS idx_jobs_target_status ON bridge_jobs(target_host, status, created_at ASC)",
        """CREATE TABLE IF NOT EXISTS heartbeats (
            component TEXT PRIMARY KEY,
            pid INTEGER NOT NULL,
            capabilities_json TEXT NOT NULL,
            updated_at REAL NOT NULL
        )""",
    )
    for stmt in statements:
        conn.execute(stmt)
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


@contextmanager
def transaction(explicit_dir: str | Path | None = None):
    root = bridge_dir(explicit_dir)
    root.mkdir(parents=True, exist_ok=True)
    db_path = root / DATABASE_NAME
    conn = _connect(db_path, readonly=False)
    try:
        conn.execute("BEGIN IMMEDIATE")
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise ValueError(f"bridge store schema {version} requires a newer client")
        if version < SCHEMA_VERSION:
            _init_schema(conn)
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()


@contextmanager
def read_only(explicit_dir: str | Path | None = None):
    db_path = bridge_dir(explicit_dir) / DATABASE_NAME
    if not db_path.is_file():
        yield None
        return
    conn = _connect(db_path, readonly=True)
    try:
        yield conn
    finally:
        conn.close()


def upsert_project(
    workdir: str | Path,
    *,
    name: str = "",
    antigravity_project_id: str = "",
    codex_project_id: str = "",
    explicit_dir: str | Path | None = None,
) -> dict[str, Any]:
    raw_dir = str(workdir).strip()
    key = normalize_workspace_key(raw_dir)
    if not key:
        raise ValueError("workdir must be non-empty")
    resolved_name = name.strip() or Path(raw_dir).name or raw_dir
    now = time.time()
    with transaction(explicit_dir) as conn:
        existing = conn.execute(
            "SELECT * FROM projects WHERE workspace_key = ?", (key,)
        ).fetchone()
        ag_id = antigravity_project_id.strip() or (existing["antigravity_project_id"] if existing else "")
        cx_id = codex_project_id.strip() or (existing["codex_project_id"] if existing else "")
        final_name = name.strip() or (existing["name"] if existing else resolved_name)
        conn.execute(
            """INSERT INTO projects (
                workspace_key, workdir, name, antigravity_project_id, codex_project_id, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(workspace_key) DO UPDATE SET
                workdir = excluded.workdir,
                name = excluded.name,
                antigravity_project_id = excluded.antigravity_project_id,
                codex_project_id = excluded.codex_project_id,
                updated_at = excluded.updated_at""",
            (key, raw_dir, final_name, ag_id, cx_id, now),
        )
        row = conn.execute("SELECT * FROM projects WHERE workspace_key = ?", (key,)).fetchone()
    return dict(row) if row else {}


def get_project(workdir: str | Path, *, explicit_dir: str | Path | None = None) -> dict[str, Any] | None:
    key = normalize_workspace_key(workdir)
    if not key:
        return None
    with read_only(explicit_dir) as conn:
        if conn is None:
            return None
        row = conn.execute("SELECT * FROM projects WHERE workspace_key = ?", (key,)).fetchone()
        return dict(row) if row else None


def upsert_session(
    host: str,
    session_id: str,
    *,
    parent_host: str = "",
    parent_session_id: str = "",
    workdir: str | Path = "",
    lane: str = "",
    title: str = "",
    status: str = "",
    backend: str = "",
    run_dir: str = "",
    model: str = "",
    explicit_dir: str | Path | None = None,
) -> dict[str, Any]:
    host_clean = str(host or "").strip().lower()
    sid_clean = str(session_id or "").strip()
    if not host_clean or not sid_clean:
        raise ValueError("host and session_id are required")
    uid = f"{host_clean}:{sid_clean}"
    raw_dir = str(workdir or "").strip()
    wkey = normalize_workspace_key(raw_dir)
    now = time.time()
    with transaction(explicit_dir) as conn:
        existing = conn.execute("SELECT * FROM sessions WHERE session_uid = ?", (uid,)).fetchone()
        p_host = parent_host.strip().lower() or (existing["parent_host"] if existing else "")
        p_sid = parent_session_id.strip() or (existing["parent_session_id"] if existing else "")
        final_workdir = raw_dir or (existing["workdir"] if existing else "")
        final_wkey = wkey or (existing["workspace_key"] if existing else "")
        final_lane = lane.strip() or (existing["lane"] if existing else "")
        final_title = title.strip() or (existing["title"] if existing else "")
        final_status = status.strip() or (existing["status"] if existing else "")
        final_backend = backend.strip() or (existing["backend"] if existing else "")
        final_run_dir = run_dir.strip() or (existing["run_dir"] if existing else "")
        final_model = model.strip() or (existing["model"] if existing else "")
        created_at = existing["created_at"] if existing else now
        conn.execute(
            """INSERT INTO sessions (
                session_uid, host, session_id, parent_host, parent_session_id,
                workspace_key, workdir, lane, title, status, backend, run_dir, model,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(session_uid) DO UPDATE SET
                parent_host = excluded.parent_host,
                parent_session_id = excluded.parent_session_id,
                workspace_key = excluded.workspace_key,
                workdir = excluded.workdir,
                lane = excluded.lane,
                title = excluded.title,
                status = excluded.status,
                backend = excluded.backend,
                run_dir = excluded.run_dir,
                model = excluded.model,
                updated_at = excluded.updated_at""",
            (
                uid, host_clean, sid_clean, p_host, p_sid,
                final_wkey, final_workdir, final_lane, final_title,
                final_status, final_backend, final_run_dir, final_model,
                created_at, now,
            ),
        )
        row = conn.execute("SELECT * FROM sessions WHERE session_uid = ?", (uid,)).fetchone()
    return dict(row) if row else {}


def list_sessions(
    *,
    host: str | None = None,
    workspace_key: str | None = None,
    workdir: str | Path | None = None,
    parent_host: str | None = None,
    parent_session_id: str | None = None,
    limit: int = 100,
    explicit_dir: str | Path | None = None,
) -> list[dict[str, Any]]:
    wkey = workspace_key or (normalize_workspace_key(workdir) if workdir else "")
    clauses: list[str] = []
    params: list[Any] = []
    if host:
        clauses.append("host = ?")
        params.append(host.strip().lower())
    if wkey:
        clauses.append("workspace_key = ?")
        params.append(wkey)
    if parent_host:
        clauses.append("parent_host = ?")
        params.append(parent_host.strip().lower())
    if parent_session_id:
        clauses.append("parent_session_id = ?")
        params.append(parent_session_id.strip())
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    bounded = max(1, min(int(limit or 100), 1000))
    with read_only(explicit_dir) as conn:
        if conn is None:
            return []
        rows = conn.execute(
            f"SELECT * FROM sessions {where} ORDER BY updated_at DESC LIMIT ?",
            (*params, bounded),
        ).fetchall()
        return [dict(row) for row in rows]


def get_session(
    host: str,
    session_id: str,
    *,
    explicit_dir: str | Path | None = None,
) -> dict[str, Any] | None:
    uid = f"{str(host or '').strip().lower()}:{str(session_id or '').strip()}"
    with read_only(explicit_dir) as conn:
        if conn is None:
            return None
        row = conn.execute("SELECT * FROM sessions WHERE session_uid = ?", (uid,)).fetchone()
        return dict(row) if row else None


def write_heartbeat(
    component: str,
    capabilities: dict[str, Any] | None = None,
    *,
    pid: int | None = None,
    explicit_dir: str | Path | None = None,
) -> None:
    comp = str(component or "").strip()
    if not comp:
        raise ValueError("component is required")
    payload = json.dumps(capabilities or {}, ensure_ascii=False, sort_keys=True)
    proc_id = int(os.getpid() if pid is None else pid)
    now = time.time()
    with transaction(explicit_dir) as conn:
        conn.execute(
            """INSERT INTO heartbeats (component, pid, capabilities_json, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(component) DO UPDATE SET
                pid = excluded.pid,
                capabilities_json = excluded.capabilities_json,
                updated_at = excluded.updated_at""",
            (comp, proc_id, payload, now),
        )


def read_heartbeat(
    component: str,
    *,
    max_age_s: float = DEFAULT_HEARTBEAT_TTL_S,
    explicit_dir: str | Path | None = None,
) -> dict[str, Any] | None:
    comp = str(component or "").strip()
    if not comp:
        return None
    with read_only(explicit_dir) as conn:
        if conn is None:
            return None
        row = conn.execute("SELECT * FROM heartbeats WHERE component = ?", (comp,)).fetchone()
        if not row:
            return None
        data = dict(row)
        try:
            data["capabilities"] = json.loads(data.get("capabilities_json") or "{}")
        except ValueError:
            data["capabilities"] = {}
        age = max(0.0, time.time() - float(data["updated_at"]))
        data["age_seconds"] = age
        data["alive"] = age <= float(max_age_s)
        return data


def is_sidecar_alive(
    component: str = "antigravity-desktop-sidecar",
    *,
    max_age_s: float = DEFAULT_HEARTBEAT_TTL_S,
    explicit_dir: str | Path | None = None,
) -> bool:
    hb = read_heartbeat(component, max_age_s=max_age_s, explicit_dir=explicit_dir)
    return bool(hb and hb.get("alive"))


def enqueue_job(
    target_host: str,
    action: str,
    payload: dict[str, Any],
    *,
    explicit_dir: str | Path | None = None,
) -> str:
    host_clean = target_host.strip().lower()
    action_clean = action.strip()
    now = time.time()
    body = json.dumps(payload or {}, ensure_ascii=False, sort_keys=True)
    with transaction(explicit_dir) as conn:
        if action_clean == "get_conversation":
            existing = conn.execute(
                """SELECT job_id FROM bridge_jobs
                WHERE target_host = ? AND action = 'get_conversation' AND status = 'pending' AND payload_json = ?
                ORDER BY created_at DESC LIMIT 1""",
                (host_clean, body),
            ).fetchone()
            if existing:
                return str(existing["job_id"])
        job_id = uuid.uuid4().hex
        conn.execute(
            """INSERT INTO bridge_jobs (
                job_id, target_host, action, payload_json, status, result_json, error, created_at, updated_at
            ) VALUES (?, ?, ?, ?, 'pending', '', '', ?, ?)""",
            (job_id, host_clean, action_clean, body, now, now),
        )
    return job_id


def claim_next_job(
    target_host: str,
    *,
    explicit_dir: str | Path | None = None,
) -> dict[str, Any] | None:
    host_clean = target_host.strip().lower()
    now = time.time()
    with transaction(explicit_dir) as conn:
        conn.execute(
            """UPDATE bridge_jobs
            SET status = 'failed', error = 'expired stale poll', updated_at = ?
            WHERE target_host = ? AND action = 'get_conversation' AND status = 'pending' AND created_at < ?""",
            (now, host_clean, now - 30.0),
        )
        row = conn.execute(
            """SELECT * FROM bridge_jobs
            WHERE target_host = ? AND status = 'pending'
            ORDER BY CASE WHEN action = 'get_conversation' THEN 1 ELSE 0 END ASC, created_at ASC LIMIT 1""",
            (host_clean,),
        ).fetchone()
        if not row:
            return None
        conn.execute(
            "UPDATE bridge_jobs SET status = 'running', updated_at = ? WHERE job_id = ?",
            (now, row["job_id"]),
        )
        job = dict(row)
        job["status"] = "running"
        try:
            job["payload"] = json.loads(job.get("payload_json") or "{}")
        except ValueError:
            job["payload"] = {}
        return job


def complete_job(
    job_id: str,
    *,
    result: dict[str, Any] | None = None,
    error: str | None = None,
    explicit_dir: str | Path | None = None,
) -> None:
    now = time.time()
    status = "failed" if error else "completed"
    res_json = json.dumps(result or {}, ensure_ascii=False) if result is not None else ""
    err_text = str(error or "")
    with transaction(explicit_dir) as conn:
        conn.execute(
            """UPDATE bridge_jobs
            SET status = ?, result_json = ?, error = ?, updated_at = ?
            WHERE job_id = ?""",
            (status, res_json, err_text, now, job_id),
        )


def get_job(job_id: str, *, explicit_dir: str | Path | None = None) -> dict[str, Any] | None:
    with read_only(explicit_dir) as conn:
        if conn is None:
            return None
        row = conn.execute("SELECT * FROM bridge_jobs WHERE job_id = ?", (job_id,)).fetchone()
        if not row:
            return None
        data = dict(row)
        try:
            data["payload"] = json.loads(data.get("payload_json") or "{}")
        except ValueError:
            data["payload"] = {}
        try:
            data["result"] = json.loads(data["result_json"]) if data.get("result_json") else None
        except ValueError:
            data["result"] = None
        return data


def wait_job(
    job_id: str,
    *,
    timeout_s: float = 15.0,
    poll_interval_s: float = 0.1,
    explicit_dir: str | Path | None = None,
) -> dict[str, Any]:
    deadline = time.monotonic() + max(0.1, float(timeout_s))
    while True:
        job = get_job(job_id, explicit_dir=explicit_dir)
        if job and job["status"] in ("completed", "failed"):
            return job
        if time.monotonic() >= deadline:
            return job or {"job_id": job_id, "status": "timeout", "result": None, "error": "timed out"}
        time.sleep(min(poll_interval_s, max(0.02, deadline - time.monotonic())))


def _extract_paths(obj: Any, found: list[str]) -> None:
    if isinstance(obj, str):
        val = obj.strip()
        if val.startswith(("file://", "/", "\\")) or (len(val) >= 3 and val[1] == ":" and val[0].isalpha()):
            found.append(val)
    elif isinstance(obj, dict):
        for key, value in obj.items():
            if key in ("path", "uri", "folderUri", "rootPath", "workdir", "directory", "folder", "root"):
                if isinstance(value, str) and value.strip():
                    found.append(value.strip())
                    continue
            _extract_paths(value, found)
    elif isinstance(obj, list):
        for item in obj:
            _extract_paths(item, found)


def discover_antigravity_projects(gemini_config_dir: str | Path | None = None) -> list[dict[str, Any]]:
    cfg_root = Path(
        gemini_config_dir or (Path.home() / ".gemini" / "config")
    ).expanduser()
    projects_dir = cfg_root / "projects"
    if not projects_dir.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for item in sorted(projects_dir.glob("*.json")):
        try:
            data = json.loads(item.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        pid = str(data.get("id") or item.stem).strip()
        name = str(data.get("name") or pid).strip()
        paths: list[str] = []
        _extract_paths(data.get("projectResources"), paths)
        _extract_paths(data.get("folders"), paths)
        _extract_paths(data.get("workspaces"), paths)
        _extract_paths(data.get("workspaceUris"), paths)
        workspace_keys = []
        seen = set()
        for raw in paths:
            key = normalize_workspace_key(raw)
            if key and key not in seen:
                seen.add(key)
                workspace_keys.append(key)
        out.append({
            "id": pid,
            "name": name,
            "workspace_keys": workspace_keys,
            "raw_paths": paths,
            "source_file": str(item),
        })
    return out


def match_antigravity_project_id(
    workdir: str | Path,
    gemini_config_dir: str | Path | None = None,
    *,
    explicit_dir: str | Path | None = None,
) -> str:
    target_key = normalize_workspace_key(workdir)
    if not target_key:
        return ""
    cached = get_project(workdir, explicit_dir=explicit_dir)
    if cached and cached.get("antigravity_project_id"):
        return str(cached["antigravity_project_id"])
    target_path = Path(target_key)
    best_id = ""
    best_len = -1
    for proj in discover_antigravity_projects(gemini_config_dir):
        for wkey in proj["workspace_keys"]:
            if wkey == target_key:
                return proj["id"]
            try:
                if target_path.is_relative_to(Path(wkey)) and len(wkey) > best_len:
                    best_len = len(wkey)
                    best_id = proj["id"]
            except ValueError:
                continue
    return best_id
