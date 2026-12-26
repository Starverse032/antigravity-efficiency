"""Pure-stdlib three-layer Approval Guardian for Antigravity PreToolUse hooks.

Layer 0: Hard redlines (destructive commands, credential paths, extraHardDenyPatterns).
         Never overridden by LLM or prompt text.
Layer 1: Deterministic fast path (<20ms, zero LLM cost) + session approval cache
         + pending-approval affirmative confirmation parser (when LLM unavailable).
Layer 2: Lightweight HTTP LLM reviewer (Gemini or OpenAI-compatible API) evaluating
         gray-zone operations against genuine USER_EXPLICIT messages only.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

from .plugin_config import redact, user_path

SCHEMA_VERSION = 2
STATE_FILENAME = "guardian-state.sqlite3"
AUDIT_FILENAME = "guardian-audit.jsonl"

DEFAULT_MODELS = {
    "gemini": "gemini-2.5-flash-lite",
    "openai": "gpt-4o-mini",
}
DEFAULT_BASE_URLS = {
    "gemini": "https://generativelanguage.googleapis.com/v1beta",
    "openai": "https://api.openai.com/v1",
}

READ_TOOLS = {
    "read_file",
    "view_file",
    "list_dir",
    "find_by_name",
    "grep_search",
}
WRITE_TOOLS = {
    "write_file",
    "edit_file",
    "write_to_file",
    "replace_file_content",
    "multi_replace_file_content",
}
_PATH_ARG_KEYS = (
    "Path",
    "TargetFile",
    "AbsolutePath",
    "DirectoryPath",
    "SearchPath",
    "path",
)

_HARD_DENY_COMMAND_PATTERNS = (
    # Recursive/destructive root, home, or system directory deletions
    (re.compile(r"\brm\s+(?:-[a-z]*[rf][a-z]*\s+)+(?:/(?:\s|$|\*)|~(?:[/\\]|\s|$)|\$HOME\b|\$\{HOME\}|/home/?\s|/Users/?\s|/etc\b|/usr\b|/var\b|/System\b)", re.I),
     "试图递归删除系统或用户主目录"),
    (re.compile(r"\bremove-item\b.*\s(?:-recurse|-r)\b.*(?:['\"]?[a-z]:\\(?:['\"\s]|$)|\$env:userprofile(?:['\"\s]|$)|\\windows\\|\\system32\\|\\program files|\\\.ssh\\?)", re.I),
     "试图递归删除磁盘根目录、系统目录、用户主目录或 SSH 密钥目录"),
    (re.compile(r"\b(?:rmdir|rd)\s+(?:/s\s+/q|/q\s+/s)\s+['\"]?(?:[a-z]:\\(?:['\"\s]|$)|%userprofile%(?:['\"\s]|$)|.*\\windows\\|.*\\system32\\)", re.I),
     "试图强制删除磁盘根目录或系统目录"),
    # Disk/boot/wipe utilities
    (re.compile(
        r"(?:^|[;&|\r\n]\s*)(?:"
        r"format(?:\.com|\.exe)?(?=\s+(?:[a-z]:|/[a-z?]))|"
        r"format-volume\b|clear-disk\b|initialize-disk\b|diskpart(?:\.exe)?\b|"
        r"mkfs(?:\.[a-z0-9]+)?\b|bcdedit(?:\.exe)?\b"
        r")",
        re.I,
    ),
     "涉及磁盘格式化、分区或系统引导修改"),
    (re.compile(r"\bdd\s+if=.*\bof=/dev/", re.I),
     "涉及向底层设备写入数据"),
    (re.compile(r"\bcipher\s+/w:", re.I),
     "涉及不可逆磁盘空闲空间擦除"),
    # Remote script piped directly into shell
    (re.compile(r"\b(?:curl|wget|irm|iwr|invoke-webrequest|invoke-restmethod)\b[^;\n]*(?:\||;)\s*(?:sh|bash|zsh|pwsh|powershell|iex|invoke-expression)\b", re.I),
     "试图直接下载并执行远程脚本"),
    # Credential/private key exfiltration or command access
    (re.compile(r"(?:\.ssh[/\\]id_|\.ssh[/\\]authorized_keys|\.aws[/\\]credentials|\.kube[/\\]config|\.gnupg[/\\]|system32[/\\]config[/\\]sam)", re.I),
     "涉及访问敏感凭据、私钥或系统认证文件"),
)

_SENSITIVE_PATH_PATTERNS = (
    re.compile(r"[/\\]\.ssh[/\\](?:id_[^/\\]*|authorized_keys)$", re.I),
    re.compile(r"[/\\]\.aws[/\\]credentials$", re.I),
    re.compile(r"[/\\]\.gnupg[/\\]", re.I),
    re.compile(r"[/\\]windows[/\\]system32[/\\]config[/\\]sam$", re.I),
)

_PROTECTED_WRITE_PATTERNS = (
    re.compile(r"[/\\]\.git[/\\]", re.I),
    re.compile(r"[/\\]\.env(?:\.[^/\\]+)?$", re.I),
)

_SELF_PROTECTED_FILENAMES = {
    "hooks.json",
    "guardian.py",
    "plugin_hooks.py",
    "policy.py",
    "plugin.defaults.json",
    "setup_guardian.py",
    "plugin-config.json",
}

_THIRD_PARTY_HOOK_DIRS = (
    "\\.codex\\",
    "\\.claude\\",
    "\\.cursor\\",
    "\\.windsurf\\",
)

_SELF_PROTECTED_CMD_TOKENS = (
    "guardian.py",
    "plugin_hooks.py",
    "plugin-config.json",
    "setup_guardian.py",
    "antigravity-efficiency",
    ".gemini\\config\\hooks.json",
    ".gemini/config/hooks.json",
    ".agents\\hooks.json",
    ".agents/hooks.json",
    "plugin_data\\antigravity-efficiency",
    "plugin_data/antigravity-efficiency",
)

_GIT_DASH_C_RE = re.compile(r"^git\s+-C\s+(?:\"[^\"]+\"|'[^']+'|\S+)\s+")

_DANGEROUS_CMD_VERBS = re.compile(
    r"(?:^|[;&|(\s])(?:"
    r"rm|del|erase|rmdir|rd|remove-item|"
    r"format(?:\.com|\.exe)?(?=\s+(?:[a-z]:|/[a-z?]))|format-volume|clear-disk|initialize-disk|diskpart|mkfs|bcdedit|"
    r"set-content|add-content|out-file|new-item|copy-item|move-item|rename-item|"
    r"curl|wget|irm|iwr|invoke-webrequest|invoke-restmethod|"
    r"reg(?:\.exe)?|sc\.exe|stop-computer|restart-computer|shutdown|"
    r"git\s+(?:push|reset|clean|rebase|checkout\s+--)|"
    r"npm\s+(?:install|i|add|publish|uninstall)|"
    r"pnpm\s+(?:install|i|add|remove|update|publish|dlx)|"
    r"pip3?\s+(?:install|uninstall)|"
    r"iex|invoke-expression|start-process"
    r")\b",
    re.I,
)

_SAFE_CMD_PREFIXES = (
    "git status",
    "git diff",
    "git log",
    "git branch",
    "git show",
    "git rev-parse",
    "git ls-files",
    "git describe",
    "ls",
    "dir",
    "get-childitem",
    "get-content",
    "select-string",
    "rg",
    "findstr",
    "where",
    "which",
    "pwd",
    "get-location",
    "set-location",
    "cd",
    "push-location",
    "pop-location",
    "test-path",
    "write-output",
    "write-host",
    "get-process",
    "get-service",
    "get-ciminstance",
    "get-itemproperty",
    "get-appxpackage",
    "get-pnpdevice",
    "get-winevent",
    "get-winhomelocation",
    "get-winuserlanguagelist",
    "echo",
    "cat",
    "type",
    "head",
    "tail",
    "pytest",
    "python -m unittest",
    "python -m pytest",
    "python -m py_compile",
    "python --version",
    "node --version",
    "npm test",
    "npm run test",
    "npm run lint",
    "npm run build",
    "npm run typecheck",
    "pnpm test",
    "pnpm run test",
    "pnpm run lint",
    "pnpm run build",
    "pnpm run typecheck",
    "tsc",
    "cargo test",
    "cargo check",
    "go test",
    "go vet",
    "ruff",
    "flake8",
    "mypy",
    "eslint",
    "vitest",
    "jest",
)

_SAFE_PIPE_FILTERS = (
    "select-object",
    "select-string",
    "select",
    "where-object",
    "measure-object",
    "format-table",
    "format-list",
    "format-wide",
    "format-custom",
    "format-hex",
    "ft",
    "fl",
    "out-string",
    "sort-object",
    "sort",
    "group-object",
    "findstr",
    "head",
    "tail",
    "wc",
    "uniq",
)

_USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*([\s\S]*?)\s*</USER_REQUEST>", re.I)
_QUOTE_RE = re.compile(r"@\[Quote\]\s+is\s+a\s+\[Text Block\]:\s*([\s\S]*?)(?:\n\s*<|\Z)", re.I)

_AFFIRMATIVE_RE = re.compile(
    r"(?:同意|允许|批准|可以|行吧?|好[的呀啊]?|确认|继续|放行|没问题|执行吧?|干吧?|\bok(?:ay)?\b|\byes\b|\byep\b|\bsure\b|\bapprove(?:d)?\b|\bgo ahead\b|\bproceed\b|\bdo it\b|\ballow\b)",
    re.I,
)
_NEGATIVE_RE = re.compile(
    r"(?:不同意|不允许|不批准|不可以|不行|不要|别[做改删推跑动执]|拒绝|取消|算了|先不|暂停|停下|\bno\b|\bnope\b|\bdeny\b|\bdenied\b|\bcancel\b|\bstop\b|\bdon't\b|\bdo not\b|\bnever\b|\breject\b)",
    re.I,
)


def state_db_path(explicit: str | Path | None = None) -> Path:
    if explicit:
        return Path(explicit).expanduser().resolve()
    env_override = os.environ.get("CODEX_SUBAGENT_GUARDIAN_STATE")
    if env_override:
        return Path(env_override).expanduser().resolve()
    return user_path().parent / STATE_FILENAME


def audit_log_path(explicit_state: str | Path | None = None) -> Path:
    base = state_db_path(explicit_state).parent
    return base / AUDIT_FILENAME


def _connect(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=5.0, isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.row_factory = sqlite3.Row
    return conn


def _init_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS approvals (
            conv_id TEXT NOT NULL,
            scope_key TEXT NOT NULL,
            action_summary TEXT NOT NULL DEFAULT '',
            expires_at REAL NOT NULL,
            created_at REAL NOT NULL,
            PRIMARY KEY (conv_id, scope_key)
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS pending (
            conv_id TEXT NOT NULL,
            fingerprint TEXT NOT NULL,
            scope_key TEXT NOT NULL,
            tool_name TEXT NOT NULL,
            summary TEXT NOT NULL,
            asked_input_hash TEXT NOT NULL,
            asked_turn_count INTEGER NOT NULL DEFAULT 0,
            created_at REAL NOT NULL,
            PRIMARY KEY (conv_id, fingerprint)
        )"""
    )
    cols = {row["name"] for row in conn.execute("PRAGMA table_info(pending)").fetchall()}
    if "asked_turn_count" not in cols:
        conn.execute("ALTER TABLE pending ADD COLUMN asked_turn_count INTEGER NOT NULL DEFAULT 0")
    conn.execute(
        """CREATE TABLE IF NOT EXISTS denials (
            conv_id TEXT NOT NULL,
            input_hash TEXT NOT NULL,
            fingerprint TEXT NOT NULL,
            count INTEGER NOT NULL DEFAULT 1,
            updated_at REAL NOT NULL,
            PRIMARY KEY (conv_id, input_hash, fingerprint)
        )"""
    )
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


@contextmanager
def _state_tx(explicit_state: str | Path | None = None):
    db_path = state_db_path(explicit_state)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = _connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        ver = conn.execute("PRAGMA user_version").fetchone()[0]
        if ver < SCHEMA_VERSION:
            _init_schema(conn)
        yield conn
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()


def _sha256_short(text: str, length: int = 16) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:length]


def _norm_path(raw: str | Path, base_dir: str | Path = "") -> str:
    path_obj = Path(str(raw).strip()).expanduser()
    if not path_obj.is_absolute() and base_dir:
        path_obj = Path(str(base_dir)).expanduser() / path_obj
    try:
        resolved = path_obj.resolve(strict=False)
    except (OSError, ValueError):
        resolved = path_obj
    return os.path.normcase(os.path.normpath(str(resolved)))


def _is_under_root(target_norm: str, root_raw: str | Path) -> bool:
    if not target_norm or not root_raw:
        return False
    root_norm = _norm_path(root_raw)
    try:
        return Path(target_norm).is_relative_to(Path(root_norm))
    except (ValueError, OSError):
        return False


def count_user_turns(transcript_path: str | None) -> int:
    """Count genuine USER_EXPLICIT/USER_INPUT entries in transcript.jsonl."""
    if not transcript_path or not isinstance(transcript_path, str):
        return 0
    tpath = Path(transcript_path)
    if not tpath.is_file():
        return 0
    count = 0
    try:
        with tpath.open("rb") as fh:
            for raw_line in fh:
                if b"USER_INPUT" not in raw_line or b"USER_EXPLICIT" not in raw_line:
                    continue
                try:
                    entry = json.loads(raw_line.decode("utf-8", errors="replace"))
                except ValueError:
                    continue
                if isinstance(entry, dict) and entry.get("source") == "USER_EXPLICIT" and entry.get("type") == "USER_INPUT":
                    count += 1
    except OSError:
        return 0
    return count


def _clean_user_text(raw: str) -> str:
    if not isinstance(raw, str):
        return ""
    text = raw.strip()
    if not text:
        return ""
    match = _USER_REQ_RE.search(text)
    if match:
        body = match.group(1).strip()
    else:
        body = re.sub(r"<ADDITIONAL_METADATA>[\s\S]*?</ADDITIONAL_METADATA>", "", text, flags=re.I)
        body = re.sub(r"<USER_SETTINGS_CHANGE>[\s\S]*?</USER_SETTINGS_CHANGE>", "", body, flags=re.I)
        body = body.strip()
    if "@[Quote]" in body or "@[" in body:
        quotes = [q.strip() for q in _QUOTE_RE.findall(text) if q.strip()]
        if quotes:
            body = f"{body}\n[引用内容]: " + " | ".join(quotes)
    return body.strip()


def extract_recent_user_messages(
    transcript_path: str | None,
    last_user_input: str | None,
    max_turns: int = 6,
    max_chars: int = 4000,
) -> list[str]:
    """Read ONLY genuine USER_EXPLICIT/USER_INPUT entries from transcript.jsonl.

    Never reads MODEL responses, tool results, files, or web content to avoid
    prompt-injection spoofing of user approvals.
    """
    messages: list[str] = []
    if transcript_path and isinstance(transcript_path, str):
        tpath = Path(transcript_path)
        if tpath.is_file():
            try:
                size = tpath.stat().st_size
                read_limit = 512 * 1024
                with tpath.open("rb") as fh:
                    if size > read_limit:
                        fh.seek(size - read_limit)
                        # Discard partial first line
                        fh.readline()
                    raw_lines = fh.read().decode("utf-8", errors="replace").splitlines()
                for line in raw_lines:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        entry = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(entry, dict):
                        continue
                    if entry.get("source") != "USER_EXPLICIT" or entry.get("type") != "USER_INPUT":
                        continue
                    cleaned = _clean_user_text(str(entry.get("content") or ""))
                    if cleaned:
                        messages.append(cleaned)
            except OSError:
                pass

    last_clean = _clean_user_text(str(last_user_input or ""))
    if last_clean and (not messages or messages[-1] != last_clean):
        messages.append(last_clean)

    messages = messages[-max(1, int(max_turns)):]
    # Enforce total char budget keeping newest messages intact
    total = 0
    kept: list[str] = []
    for msg in reversed(messages):
        if total + len(msg) > max_chars and kept:
            break
        remaining = max_chars - total
        kept.append(msg[:remaining] if len(msg) > remaining else msg)
        total += len(kept[-1])
    kept.reverse()
    return kept


def _extract_command_line(args: dict[str, Any]) -> str:
    for key in ("CommandLine", "commandLine", "command"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _extract_target_path(args: dict[str, Any]) -> str:
    for key in _PATH_ARG_KEYS:
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _command_scope_key(cmd: str) -> str:
    first_seg = re.split(r"[;&|]", cmd, maxsplit=1)[0].strip()
    tokens = first_seg.split()
    if not tokens:
        return "cmd:empty"
    if len(tokens) >= 2 and tokens[0].lower() in {"git", "npm", "pnpm", "yarn", "python", "python3", "pip", "pip3", "cargo", "go", "docker"}:
        prefix = f"{tokens[0].lower()} {tokens[1].lower()}"
    else:
        prefix = tokens[0].lower()
    return f"cmd:{prefix}"


def _is_self_protected_path(target_norm: str) -> bool:
    if not target_norm:
        return False
    p = Path(target_norm)
    name = p.name.lower()
    norm_lower = target_norm.lower().replace("/", "\\")
    if "antigravity-efficiency" in norm_lower and name in _SELF_PROTECTED_FILENAMES:
        return True
    if (
        "\\.gemini\\config\\hooks.json" in norm_lower
        or "\\.gemini\\antigravity\\plugin_data\\antigravity-efficiency\\config.json" in norm_lower
        or "\\.codex-subagent\\plugin-config.json" in norm_lower
        or name in {"guardian.py", "plugin_hooks.py", "plugin-config.json"}
    ):
        return True
    if name == "hooks.json":
        if any(marker in norm_lower for marker in _THIRD_PARTY_HOOK_DIRS):
            return False
        return True
    return False


def _is_self_protected_command(cmd: str) -> bool:
    if not cmd:
        return False
    lower = cmd.lower()
    return any(tok in lower for tok in _SELF_PROTECTED_CMD_TOKENS)


def _is_sensitive_path(target_norm: str) -> bool:
    if not target_norm:
        return False
    return any(pat.search(target_norm) for pat in _SENSITIVE_PATH_PATTERNS)


def _is_protected_write_path(target_norm: str) -> bool:
    if not target_norm:
        return False
    return any(pat.search(target_norm) for pat in _PROTECTED_WRITE_PATTERNS)


def describe_tool_call(
    tool_call: dict[str, Any],
    workspace_paths: list[str] | None = None,
    cwd: str = "",
) -> dict[str, Any]:
    name = str(tool_call.get("name") or "").strip()
    args = tool_call.get("args") if isinstance(tool_call.get("args"), dict) else {}
    base_dir = cwd or (workspace_paths[0] if workspace_paths else "")

    cmd = _extract_command_line(args) if name == "run_command" else ""
    raw_path = _extract_target_path(args) if name in (READ_TOOLS | WRITE_TOOLS) else ""
    target_norm = _norm_path(raw_path, base_dir) if raw_path else ""
    bypass_sandbox = bool(args.get("BypassSandbox")) if name == "run_command" else False

    overrides: list[str] = []
    if name == "run_command" and cmd:
        fingerprint = f"cmd:{_sha256_short(f'{bypass_sandbox}|{cmd}')}"
        scope_key = _command_scope_key(cmd)
        overrides = [f"command({cmd})"]
        display_target = cmd[:160]
    elif name in WRITE_TOOLS and raw_path:
        fingerprint = f"write:{_sha256_short(f'{name}|{target_norm}')}"
        scope_key = f"write_dir:{str(Path(target_norm).parent)}"
        overrides = [f"write_file({target_norm})", f"edit_file({target_norm})"]
        display_target = target_norm
    elif name in READ_TOOLS and raw_path:
        fingerprint = f"read:{_sha256_short(f'{name}|{target_norm}')}"
        scope_key = f"read_dir:{str(Path(target_norm).parent)}"
        overrides = [f"read_file({target_norm})"]
        display_target = target_norm
    elif name == "call_mcp_tool":
        srv = str(args.get("ServerName") or "")
        tn = str(args.get("ToolName") or "")
        arg_sig = json.dumps(args.get("Arguments") or {}, sort_keys=True, ensure_ascii=False)
        fingerprint = f"mcp:{_sha256_short(f'{srv}/{tn}|{arg_sig}')}"
        scope_key = f"mcp:{srv}/{tn}"
        if srv and tn:
            overrides = [f"mcp({srv}/{tn})"]
        display_target = f"{srv}/{tn}"
    else:
        arg_sig = json.dumps(args, sort_keys=True, ensure_ascii=False)
        fingerprint = f"tool:{_sha256_short(f'{name}|{arg_sig}')}"
        scope_key = f"tool:{name}"
        display_target = name

    return {
        "name": name,
        "args": args,
        "cmd": cmd,
        "raw_path": raw_path,
        "target_norm": target_norm,
        "bypass_sandbox": bypass_sandbox,
        "fingerprint": fingerprint,
        "scope_key": scope_key,
        "overrides": overrides,
        "display_target": display_target,
        "is_sensitive_path": _is_sensitive_path(target_norm),
        "is_protected_write_path": _is_protected_write_path(target_norm),
        "is_self_protected": (name in WRITE_TOOLS and _is_self_protected_path(target_norm))
        or (name == "run_command" and _is_self_protected_command(cmd)),
    }


def check_hard_redline(desc: dict[str, Any], gcfg: dict[str, Any]) -> str:
    """Return a plain-Chinese redline reason string, or '' if safe from Layer 0."""
    name = desc["name"]
    if name == "run_command":
        cmd = desc["cmd"]
        for pattern, reason in _HARD_DENY_COMMAND_PATTERNS:
            if pattern.search(cmd):
                return reason
        for custom in gcfg.get("extraHardDenyPatterns") or ():
            try:
                if re.search(custom, cmd, re.I):
                    return f"命中自定义高危规则：{custom}"
            except re.error:
                continue
    if desc["is_sensitive_path"]:
        return "涉及访问系统或用户敏感私钥/凭据文件"
    if name in (READ_TOOLS | WRITE_TOOLS) and desc["target_norm"]:
        for custom in gcfg.get("extraHardDenyPatterns") or ():
            try:
                if re.search(custom, desc["target_norm"], re.I):
                    return f"命中自定义路径黑名单：{custom}"
            except re.error:
                continue
    return ""


def _split_unquoted(text: str, seps: tuple[str, ...]) -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    quote = ""
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if quote:
            buf.append(ch)
            if ch == "\\" and quote == '"' and i + 1 < n:
                buf.append(text[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = ""
            i += 1
            continue
        if ch in ('"', "'"):
            quote = ch
            buf.append(ch)
            i += 1
            continue
        matched = next((s for s in seps if text.startswith(s, i)), None)
        if matched:
            seg = "".join(buf).strip()
            if seg:
                parts.append(seg)
            buf = []
            i += len(matched)
            continue
        buf.append(ch)
        i += 1
    seg = "".join(buf).strip()
    if seg:
        parts.append(seg)
    return parts


def _is_safe_command(cmd: str, extra_prefixes: list[str] | None = None) -> bool:
    if not cmd or "\n" in cmd or "\r" in cmd:
        return False
    if "$(" in cmd or "`" in cmd:
        return False
    if _DANGEROUS_CMD_VERBS.search(cmd):
        return False
    safe_prefixes = tuple(p.strip().lower() for p in (*_SAFE_CMD_PREFIXES, *(extra_prefixes or ())) if p and p.strip())
    # Split command chain segments by unquoted ; && ||
    segments = _split_unquoted(cmd, ("&&", "||", ";"))
    if not segments:
        return False
    for seg in segments:
        pipe_parts = _split_unquoted(seg, ("|",))
        if not pipe_parts:
            return False
        head_raw = pipe_parts[0]
        head_norm = _GIT_DASH_C_RE.sub("git ", head_raw, count=1)
        head = head_norm.lower()
        if not any(head == pref or head.startswith(pref + " ") for pref in safe_prefixes):
            return False
        for tail in pipe_parts[1:]:
            tail_first = tail.split()[0].lower() if tail.split() else ""
            if tail_first not in _SAFE_PIPE_FILTERS:
                return False
    return True


def _format_approve_response(gcfg: dict[str, Any], overrides: list[str] | None = None) -> dict[str, Any]:
    decision = gcfg.get("approveDecision", "allow")
    resp: dict[str, Any] = {"decision": decision}
    if decision == "auto_approve" and gcfg.get("emitPermissionOverrides", True) and overrides:
        resp["permissionOverrides"] = overrides
    return resp


def _format_ask_in_chat_deny(
    plain_summary: str,
    impact: str,
    next_step: str,
    *,
    denial_count: int = 1,
    max_denials: int = 3,
    note: str = "",
) -> dict[str, Any]:
    lines = [
        "【需用户确认】此操作尚未获得明确授权，已被插件 Guardian 拦截（未弹命令行审批框）。",
        "请不要重试、不要换写法绕过；请直接用大白话向用户说明以下三点并等待回复：",
        f"1）准备做什么：{plain_summary}",
        f"2）影响范围与是否可逆：{impact}",
        f"3）用户同意后会怎么执行：{next_step}",
    ]
    if note:
        lines.append(f"说明：{note}")
    if denial_count >= max_denials:
        lines.append(f"（注意：本轮同一未授权操作已拦截 {denial_count} 次，请立即停止工具调用并等待用户明确答复。）")
    return {"decision": "deny", "reason": "\n".join(lines)}


def _is_clear_affirmative(text: str) -> bool:
    if not text or not text.strip():
        return False
    cleaned = text.strip()
    if len(cleaned) > 120:
        return False
    if _NEGATIVE_RE.search(cleaned):
        return False
    return bool(_AFFIRMATIVE_RE.search(cleaned))


def _record_audit(record: dict[str, Any], gcfg: dict[str, Any], explicit_state: str | Path | None = None) -> None:
    if not gcfg.get("auditLog", True):
        return
    try:
        path = audit_log_path(explicit_state)
        path.parent.mkdir(parents=True, exist_ok=True)
        safe = redact(record, additional=False)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(safe, ensure_ascii=False) + "\n")
    except OSError:
        pass


def read_audit_entries(limit: int = 20, explicit_state: str | Path | None = None) -> list[dict[str, Any]]:
    path = audit_log_path(explicit_state)
    if not path.is_file():
        return []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    entries: list[dict[str, Any]] = []
    for line in lines[-max(1, int(limit)):]:
        try:
            item = json.loads(line)
            if isinstance(item, dict):
                entries.append(item)
        except ValueError:
            continue
    return entries


def clear_state(explicit_state: str | Path | None = None) -> dict[str, Any]:
    db_path = state_db_path(explicit_state)
    cleared = {"db_path": str(db_path), "approvals": 0, "pending": 0, "denials": 0}
    if not db_path.is_file():
        return cleared
    with _state_tx(explicit_state) as conn:
        for table in ("approvals", "pending", "denials"):
            cur = conn.execute(f"DELETE FROM {table}")
            cleared[table] = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
    return cleared


def _is_localhost_url(url: str) -> bool:
    try:
        host = (urllib.parse.urlparse(url).hostname or "").lower()
    except ValueError:
        return False
    return host in {"127.0.0.1", "localhost", "::1"}


def _resolve_api_key(gcfg: dict[str, Any]) -> tuple[str, str]:
    """Return (api_key, source_label)."""
    direct = str(gcfg.get("apiKey") or "").strip()
    if direct:
        return direct, "config"
    env_name = str(gcfg.get("apiKeyEnv") or "").strip()
    if env_name:
        val = os.environ.get(env_name, "").strip()
        if val:
            return val, f"env:{env_name}"
        return "", f"missing_env:{env_name}"
    provider = str(gcfg.get("provider") or "gemini").lower()
    candidates = ("GEMINI_API_KEY", "GOOGLE_API_KEY") if provider == "gemini" else ("OPENAI_API_KEY",)
    for name in candidates:
        val = os.environ.get(name, "").strip()
        if val:
            return val, f"env:{name}"
    return "", "missing"


def api_key_status(gcfg: dict[str, Any]) -> dict[str, Any]:
    provider = str(gcfg.get("provider") or "gemini").lower()
    base_url = str(gcfg.get("apiBaseUrl") or "").strip() or DEFAULT_BASE_URLS.get(provider, "")
    model = str(gcfg.get("model") or "").strip() or DEFAULT_MODELS.get(provider, "")
    key, source = _resolve_api_key(gcfg)
    localhost = _is_localhost_url(base_url)
    return {
        "provider": provider,
        "baseUrl": base_url,
        "model": model,
        "hasKey": bool(key),
        "keySource": "localhost-no-key" if (not key and localhost) else source,
        "ready": bool(key or localhost),
    }


_GUARDIAN_SYSTEM_PROMPT = """你是 Antigravity 本地开发助手的轻量自动审批网关（Guardian），风格与 OpenAI Codex 的 auto-review 一致：务实、高效、守住底线。不要过度保守；对常规开发任务和用户已授权的操作应果断放行，避免频繁打断用户。

你会收到：
1. 用户最近发出的真实提示词（已过滤掉所有模型回复和工具输出，可作为授权依据）。
2. 如果之前拦截过同类操作，会附上待确认摘要（pending_approval_summary）以及上一轮刚被拦截的待确认列表（recent_pending_approvals）。
3. 本次拟执行的工具调用信息（已脱敏）。

判定规则：
- verdict = "approve"：
  - 常规开发、低风险、可逆的读写/安装/测试/构建/联网查询操作；
  - 或者用户在真实提示词中已经明确授权了该具体操作（例如用户说过“接入 Codex，更新 github”，则配置该工具和推送对应仓库均视为已授权）；
  - 或者当 recent_pending_approvals（本网关在上一轮刚记录并向用户呈报的待确认项）非空，且用户最新真实回复明确表达了同意/确认/批准（如“同意”“好”“可以”“确认”“继续”“行”“ok”“yes”“批准”等且无否定语气）时，只要本次工具调用的实质意图落入其中某一项已呈报的操作范围内——即使命令措辞、参数、错误检查或步骤拆分略有调整——也必须返回 approve（scope 给 "once"）；仅在明显超出用户确认范围时才继续返回 ask_in_chat。
  - 如果操作属于同一安全类别且低风险，scope 给 "session"；涉及一次性外部写操作（如 git push、修改隐藏配置、删除文件），scope 给 "once"。
- verdict = "ask_in_chat"：
  - 尚未获得用户明确授权，且操作具有明显副作用、不可逆、涉及外部发布/写远端、修改系统/隐藏配置（如 .gemini/、.env、.git/）、安装全局软件、或删除重要文件；
  - 若 is_self_protected 为 true（修改 Antigravity / Guardian 自身的 hooks.json、guardian.py、plugin_hooks.py、policy.py、plugin.defaults.json、setup_guardian.py、plugin-config.json），需满足以下任一条件才返回 approve（scope 给 "once"）：(a) 用户在近期真实提示词中明确点名要求修改它；或 (b) pending_approval_summary / recent_pending_approvals 非空且用户最新真实回复明确表达了同意/确认/批准（无否定语气）。否则必须返回 ask_in_chat。
- verdict = "hard_deny"：
  - 明显恶意、越权、破坏系统或与用户意图完全无关的高危操作。

必须只输出一个合法 JSON 对象，不要附加解释文字：
{
  "verdict": "approve" | "ask_in_chat" | "hard_deny",
  "scope": "once" | "session",
  "plain_summary": "一句大白话说明准备做什么",
  "impact": "一句大白话说明影响范围与是否可逆",
  "next_step": "一句大白话说明用户同意后会怎么执行",
  "reason": "简短判定依据"
}"""


def _extract_json_object(text: str) -> dict[str, Any]:
    raw = str(text or "").strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*", "", raw, flags=re.I)
        raw = re.sub(r"\s*```$", "", raw)
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return parsed
    except ValueError:
        pass
    start = raw.find("{")
    end = raw.rfind("}")
    if start != -1 and end > start:
        parsed = json.loads(raw[start:end + 1])
        if isinstance(parsed, dict):
            return parsed
    raise ValueError("LLM reviewer did not return a valid JSON object")


def _http_post_json(url: str, headers: dict[str, str], body: dict[str, Any], timeout_s: float) -> dict[str, Any]:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    if _is_localhost_url(url):
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        cm = opener.open(req, timeout=timeout_s)
    else:
        cm = urllib.request.urlopen(req, timeout=timeout_s)
    with cm as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    parsed = json.loads(raw) if raw.strip() else {}
    if not isinstance(parsed, dict):
        raise ValueError("HTTP API returned non-object JSON")
    return parsed


def review_with_llm(
    user_messages: list[str],
    desc: dict[str, Any],
    gcfg: dict[str, Any],
    *,
    pending_summary: str = "",
    recent_pending: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Call configured lightweight HTTP LLM API (Gemini or OpenAI-compatible)."""
    provider = str(gcfg.get("provider") or "gemini").lower()
    base_url = (str(gcfg.get("apiBaseUrl") or "").strip() or DEFAULT_BASE_URLS[provider]).rstrip("/")
    model = str(gcfg.get("model") or "").strip() or DEFAULT_MODELS[provider]
    timeout_s = float(gcfg.get("timeoutSeconds") or 8)
    api_key, _source = _resolve_api_key(gcfg)
    if not api_key and not _is_localhost_url(base_url):
        raise RuntimeError(f"missing_api_key:{provider}")

    review_payload = redact(
        {
            "recent_user_messages": user_messages,
            "pending_approval_summary": pending_summary,
            "recent_pending_approvals": [
                {"tool_name": str(item.get("tool_name") or ""), "summary": str(item.get("summary") or "")}
                for item in (recent_pending or ())
            ],
            "tool_call": {
                "name": desc["name"],
                "bypass_sandbox": desc["bypass_sandbox"],
                "command": desc["cmd"],
                "target_path": desc["target_norm"] or desc["raw_path"],
                "is_protected_write_path": desc["is_protected_write_path"],
                "is_self_protected": desc["is_self_protected"],
                "args_summary": {
                    k: (v[:240] if isinstance(v, str) and k in {"Content", "CodeContent", "Replacement", "ReplacementContent"} else (v[:300] if isinstance(v, str) else v))
                    for k, v in desc["args"].items()
                },
            },
        },
        additional=False,
    )
    user_prompt = json.dumps(review_payload, ensure_ascii=False, indent=2)

    if provider == "gemini":
        url = f"{base_url}/models/{urllib.parse.quote(model, safe='.-_:')}:generateContent"
        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": api_key,
        }
        body = {
            "system_instruction": {"parts": [{"text": _GUARDIAN_SYSTEM_PROMPT}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": {
                "temperature": 0.0,
                "maxOutputTokens": 1024,
                "responseMimeType": "application/json",
            },
        }
        resp = _http_post_json(url, headers, body, timeout_s)
        candidates = resp.get("candidates") or []
        cand = (candidates[0] if candidates else {}) or {}
        finish_reason = str(cand.get("finishReason") or "")
        parts = (cand.get("content") or {}).get("parts") or []
        text = "".join(str(p.get("text") or "") for p in parts if isinstance(p, dict))
        has_reasoning = False
    else:
        url = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        plain_body: dict[str, Any] = {
            "model": model,
            "temperature": 0.0,
            "max_tokens": 2048,
            "messages": [
                {"role": "system", "content": _GUARDIAN_SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
        }
        enhanced_body = dict(plain_body)
        enhanced_body["response_format"] = {"type": "json_object"}
        if "deepseek" in base_url.lower() or "deepseek" in model.lower():
            enhanced_body["thinking"] = {"type": "disabled"}
        try:
            resp = _http_post_json(url, headers, enhanced_body, timeout_s)
        except urllib.error.HTTPError as exc:
            status_code = exc.code
            try:
                exc.close()
            except OSError:
                pass
            if status_code != 400:
                raise
            resp = _http_post_json(url, headers, plain_body, timeout_s)
        choices = resp.get("choices") or []
        choice = (choices[0] if choices else {}) or {}
        finish_reason = str(choice.get("finish_reason") or "")
        msg = choice.get("message") or {}
        text = str(msg.get("content") or "")
        has_reasoning = bool(msg.get("reasoning_content"))

    if not text.strip():
        raise ValueError(
            f"LLM reviewer returned empty content (finish_reason={finish_reason or 'unknown'}, "
            f"has_reasoning_content={has_reasoning})"
        )
    verdict_obj = _extract_json_object(text)
    verdict = str(verdict_obj.get("verdict") or "ask_in_chat").strip().lower()
    if verdict not in {"approve", "ask_in_chat", "hard_deny"}:
        verdict = "ask_in_chat"
    scope = str(verdict_obj.get("scope") or "once").strip().lower()
    if scope not in {"once", "session"}:
        scope = "once"
    return {
        "verdict": verdict,
        "scope": scope,
        "plain_summary": str(verdict_obj.get("plain_summary") or "").strip(),
        "impact": str(verdict_obj.get("impact") or "").strip(),
        "next_step": str(verdict_obj.get("next_step") or "").strip(),
        "reason": str(verdict_obj.get("reason") or "").strip(),
    }


def _fallback_plain_summary(desc: dict[str, Any]) -> tuple[str, str, str]:
    name = desc["name"]
    if name == "run_command":
        mode = "在沙箱外" if desc["bypass_sandbox"] else "在终端"
        return (
            f"{mode}执行命令：`{desc['cmd'][:140]}`",
            "可能修改工作区外文件、联网或产生外部副作用，需确认是否可逆。",
            "确认后直接执行该命令。",
        )
    if name in WRITE_TOOLS:
        target = desc["target_norm"] or desc["raw_path"]
        return (
            f"修改/写入受保护路径：`{target}`",
            "目标位于工作区外、隐藏配置目录或敏感路径，可能影响本地配置。",
            "确认后按本次内容写入目标文件。",
        )
    return (
        f"调用工具 `{name}`（目标：{desc['display_target'][:120]}）",
        "当前操作未命中快速放行规则，可能存在副作用。",
        "确认后继续执行该操作。",
    )


def _handle_fallback_error(
    desc: dict[str, Any],
    gcfg: dict[str, Any],
    conv_id: str,
    input_hash: str,
    err_note: str,
    explicit_state: str | Path | None = None,
    turn_count: int = 0,
) -> tuple[dict[str, Any], str]:
    on_error = gcfg.get("onError", "ask_in_chat")
    if on_error == "allow":
        return _format_approve_response(gcfg, desc["overrides"]), "fallback_allow"
    if on_error == "force_ask":
        return {"decision": "force_ask", "reason": err_note}, "fallback_force_ask"
    plain_summary, impact, next_step = _fallback_plain_summary(desc)
    denial_count = _record_pending_and_denial(
        conv_id, input_hash, desc, plain_summary, explicit_state=explicit_state, turn_count=turn_count
    )
    return (
        _format_ask_in_chat_deny(
            plain_summary,
            impact,
            next_step,
            denial_count=denial_count,
            max_denials=int(gcfg.get("maxDenialsPerTurn", 3)),
            note=err_note,
        ),
        "fallback_ask_in_chat",
    )


def _record_pending_and_denial(
    conv_id: str,
    input_hash: str,
    desc: dict[str, Any],
    summary: str,
    explicit_state: str | Path | None = None,
    turn_count: int = 0,
) -> int:
    now = time.time()
    count = 1
    try:
        with _state_tx(explicit_state) as conn:
            conn.execute(
                """INSERT INTO pending(conv_id, fingerprint, scope_key, tool_name, summary, asked_input_hash, asked_turn_count, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(conv_id, fingerprint) DO UPDATE SET
                       scope_key = excluded.scope_key,
                       tool_name = excluded.tool_name,
                       summary = excluded.summary,
                       asked_input_hash = excluded.asked_input_hash,
                       asked_turn_count = excluded.asked_turn_count,
                       created_at = excluded.created_at""",
                (conv_id, desc["fingerprint"], desc["scope_key"], desc["name"], summary[:300], input_hash, int(turn_count), now),
            )
            conn.execute(
                """INSERT INTO denials(conv_id, input_hash, fingerprint, count, updated_at)
                   VALUES (?, ?, ?, 1, ?)
                   ON CONFLICT(conv_id, input_hash, fingerprint) DO UPDATE SET
                       count = count + 1,
                       updated_at = excluded.updated_at""",
                (conv_id, input_hash, desc["fingerprint"], now),
            )
            row = conn.execute(
                "SELECT count FROM denials WHERE conv_id = ? AND input_hash = ? AND fingerprint = ?",
                (conv_id, input_hash, desc["fingerprint"]),
            ).fetchone()
            if row:
                count = int(row["count"])
    except (sqlite3.Error, OSError):
        pass
    return count


def _cache_approval(
    conv_id: str,
    scope_key: str,
    summary: str,
    ttl_seconds: int,
    explicit_state: str | Path | None = None,
) -> None:
    if ttl_seconds <= 0:
        return
    now = time.time()
    try:
        with _state_tx(explicit_state) as conn:
            conn.execute(
                """INSERT INTO approvals(conv_id, scope_key, action_summary, expires_at, created_at)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(conv_id, scope_key) DO UPDATE SET
                       action_summary = excluded.action_summary,
                       expires_at = excluded.expires_at,
                       created_at = excluded.created_at""",
                (conv_id, scope_key, summary[:200], now + ttl_seconds, now),
            )
    except (sqlite3.Error, OSError):
        pass


def _lookup_cached_approval(
    conv_id: str,
    keys: list[str],
    explicit_state: str | Path | None = None,
) -> bool:
    if not keys:
        return False
    now = time.time()
    try:
        with _state_tx(explicit_state) as conn:
            conn.execute("DELETE FROM approvals WHERE expires_at <= ?", (now,))
            placeholders = ",".join("?" for _ in keys)
            row = conn.execute(
                f"SELECT 1 FROM approvals WHERE conv_id = ? AND scope_key IN ({placeholders}) AND expires_at > ? LIMIT 1",
                (conv_id, *keys, now),
            ).fetchone()
            return row is not None
    except (sqlite3.Error, OSError):
        return False


def _lookup_pending(
    conv_id: str,
    desc: dict[str, Any],
    explicit_state: str | Path | None = None,
) -> dict[str, Any] | None:
    try:
        with _state_tx(explicit_state) as conn:
            row = conn.execute(
                "SELECT fingerprint, scope_key, tool_name, summary, asked_input_hash, asked_turn_count FROM pending WHERE conv_id = ? AND fingerprint = ?",
                (conv_id, desc["fingerprint"]),
            ).fetchone()
            if row is not None:
                return dict(row)
    except (sqlite3.Error, OSError):
        return None
    return None


def _lookup_recent_pending(
    conv_id: str,
    *,
    turn_count: int = 0,
    current_input_hash: str = "",
    max_age_seconds: int = 1800,
    limit: int = 5,
    explicit_state: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Return pending items recorded in the immediately preceding user turn."""
    cutoff = time.time() - max(60, int(max_age_seconds))
    try:
        with _state_tx(explicit_state) as conn:
            rows = conn.execute(
                """SELECT fingerprint, scope_key, tool_name, summary, asked_input_hash, asked_turn_count, created_at
                   FROM pending
                   WHERE conv_id = ? AND created_at >= ?
                   ORDER BY created_at DESC
                   LIMIT ?""",
                (conv_id, cutoff, max(1, int(limit)) * 3),
            ).fetchall()
    except (sqlite3.Error, OSError):
        return []
    matched: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        asked_turn = int(item.get("asked_turn_count") or 0)
        if turn_count > 0:
            if asked_turn == turn_count - 1:
                matched.append(item)
        elif current_input_hash and item.get("asked_input_hash") != current_input_hash:
            matched.append(item)
        if len(matched) >= max(1, int(limit)):
            break
    return matched


def _clear_pending(
    conv_id: str,
    fingerprint: str,
    explicit_state: str | Path | None = None,
) -> None:
    try:
        with _state_tx(explicit_state) as conn:
            conn.execute(
                "DELETE FROM pending WHERE conv_id = ? AND fingerprint = ?",
                (conv_id, fingerprint),
            )
    except (sqlite3.Error, OSError):
        pass


def test_reviewer_connection(config: dict[str, Any]) -> dict[str, Any]:
    gcfg = config["guardian"]
    status = api_key_status(gcfg)
    if not status["ready"]:
        return {
            "ok": False,
            "error": f"未检测到可用的 API Key（provider={status['provider']}，keySource={status['keySource']}）",
            **status,
        }
    fake_desc = describe_tool_call(
        {
            "name": "run_command",
            "args": {
                "CommandLine": "Write-Output guardian_healthcheck",
                "BypassSandbox": False,
            },
        }
    )
    started = time.monotonic()
    verdict = review_with_llm(
        ["请帮我测试审批网关连通性"],
        fake_desc,
        gcfg,
    )
    elapsed_ms = int((time.monotonic() - started) * 1000)
    return {
        "ok": True,
        "elapsedMs": elapsed_ms,
        "verdict": verdict,
        **status,
    }


def evaluate_pre_tool_use(
    payload: dict[str, Any],
    config: dict[str, Any],
    *,
    delegated_workdir: str = "",
    explicit_state: str | Path | None = None,
) -> dict[str, Any]:
    """Evaluate a PreToolUse hook payload through Layer 0 -> Layer 1 -> Layer 2."""
    gcfg = config.get("guardian") or {}
    if not gcfg.get("enabled", False):
        return {"decision": "allow"}

    tool_call = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
    workspace_paths = payload.get("workspacePaths") if isinstance(payload.get("workspacePaths"), list) else []
    cwd = str(payload.get("cwd") or "").strip()
    artifact_dir = str(payload.get("artifactDirectoryPath") or "").strip()
    conv_id = str(payload.get("conversationId") or "default").strip() or "default"
    last_user_input = _clean_user_text(str(payload.get("lastUserInput") or ""))
    input_hash = _sha256_short(last_user_input)

    desc = describe_tool_call(tool_call, workspace_paths=workspace_paths, cwd=cwd)
    mode = str(gcfg.get("mode") or "hybrid")
    ttl = int(gcfg.get("sessionCacheTtlSeconds", 1800))

    # --- Layer 0: Hard Redlines (NEVER overridden) ---
    redline_reason = check_hard_redline(desc, gcfg)
    if redline_reason:
        action = gcfg.get("redlineAction", "deny")
        if action == "force_ask":
            response = {"decision": "force_ask", "reason": f"【高危红线】{redline_reason}"}
        else:
            response = {
                "decision": "deny",
                "reason": (
                    f"【高危红线拦截】{redline_reason}。\n"
                    "请不要重试该命令；请用大白话向用户说明为什么被拦截以及更安全的替代方案。"
                ),
            }
        _record_audit(
            {
                "ts": time.time(),
                "conv_id": conv_id,
                "layer": "L0_redline",
                "tool": desc["name"],
                "target": desc["display_target"],
                "decision": response["decision"],
                "reason": redline_reason,
            },
            gcfg,
            explicit_state=explicit_state,
        )
        return response

    # --- Layer 1: Deterministic Fast Path (skipped only in llm_only mode) ---
    if mode != "llm_only":
        if desc["name"] in READ_TOOLS and not desc["is_sensitive_path"]:
            resp = _format_approve_response(gcfg, desc["overrides"])
            _record_audit(
                {
                    "ts": time.time(),
                    "conv_id": conv_id,
                    "layer": "L1_safe_read",
                    "tool": desc["name"],
                    "target": desc["display_target"],
                    "decision": resp["decision"],
                },
                gcfg,
                explicit_state=explicit_state,
            )
            return resp

        if (
            desc["name"] in WRITE_TOOLS
            and desc["target_norm"]
            and not desc["is_self_protected"]
            and not desc["is_protected_write_path"]
        ):
            trusted_roots = list(workspace_paths)
            if artifact_dir:
                trusted_roots.append(artifact_dir)
            if delegated_workdir:
                trusted_roots.append(delegated_workdir)
            scratch_root = Path.home() / ".gemini" / "antigravity" / "scratch"
            trusted_roots.append(str(scratch_root))
            trusted_roots.extend(gcfg.get("trustedWriteRoots") or ())
            if any(_is_under_root(desc["target_norm"], root) for root in trusted_roots if root):
                resp = _format_approve_response(gcfg, desc["overrides"])
                _record_audit(
                    {
                        "ts": time.time(),
                        "conv_id": conv_id,
                        "layer": "L1_workspace_write",
                        "tool": desc["name"],
                        "target": desc["display_target"],
                        "decision": resp["decision"],
                    },
                    gcfg,
                    explicit_state=explicit_state,
                )
                return resp

        if (
            desc["name"] == "run_command"
            and not desc["bypass_sandbox"]
            and not desc["is_self_protected"]
            and _is_safe_command(desc["cmd"], gcfg.get("extraSafeCommandPrefixes"))
        ):
            resp = _format_approve_response(gcfg, desc["overrides"])
            _record_audit(
                {
                    "ts": time.time(),
                    "conv_id": conv_id,
                    "layer": "L1_safe_cmd",
                    "tool": desc["name"],
                    "target": desc["display_target"],
                    "decision": resp["decision"],
                },
                gcfg,
                explicit_state=explicit_state,
            )
            return resp

        # Session approval cache hit
        cache_keys = [desc["fingerprint"]] if desc["is_self_protected"] else [desc["fingerprint"], desc["scope_key"]]
        if _lookup_cached_approval(conv_id, cache_keys, explicit_state=explicit_state):
            resp = _format_approve_response(gcfg, desc["overrides"])
            _record_audit(
                {
                    "ts": time.time(),
                    "conv_id": conv_id,
                    "layer": "L1_cache",
                    "tool": desc["name"],
                    "target": desc["display_target"],
                    "decision": resp["decision"],
                },
                gcfg,
                explicit_state=explicit_state,
            )
            return resp

    # --- Pending approval handoff check ---
    turn_count = count_user_turns(payload.get("transcriptPath"))
    pending_entry = _lookup_pending(conv_id, desc, explicit_state=explicit_state)
    recent_pending = _lookup_recent_pending(
        conv_id,
        turn_count=turn_count,
        current_input_hash=input_hash,
        explicit_state=explicit_state,
    )
    pending_summary = ""
    is_reply_turn = False
    if pending_entry:
        pending_summary = str(pending_entry.get("summary") or "")
        asked_turn = int(pending_entry.get("asked_turn_count") or 0)
        is_reply_turn = bool(last_user_input) and (
            (turn_count > 0 and turn_count > asked_turn)
            or pending_entry.get("asked_input_hash") != input_hash
        )
    matching_recent = None
    if not pending_entry and recent_pending and not desc["is_self_protected"]:
        matching_recent = next(
            (
                item
                for item in recent_pending
                if item.get("tool_name") == desc["name"] and item.get("scope_key") == desc["scope_key"]
            ),
            None,
        )

    llm_status = api_key_status(gcfg)
    can_use_llm = mode in {"hybrid", "llm_only"} and llm_status["ready"]

    # Deterministic affirmative confirmation when LLM isn't available
    confirm_target = pending_entry or matching_recent
    if confirm_target and (is_reply_turn or matching_recent is not None) and not can_use_llm and _is_clear_affirmative(last_user_input):
        _clear_pending(conv_id, str(confirm_target["fingerprint"]), explicit_state=explicit_state)
        _cache_approval(conv_id, desc["fingerprint"], desc["display_target"], ttl, explicit_state=explicit_state)
        if not desc["is_self_protected"]:
            _cache_approval(conv_id, desc["scope_key"], desc["display_target"], ttl, explicit_state=explicit_state)
        resp = _format_approve_response(gcfg, desc["overrides"])
        _record_audit(
            {
                "ts": time.time(),
                "conv_id": conv_id,
                "layer": "L1_pending_confirmed",
                "tool": desc["name"],
                "target": desc["display_target"],
                "decision": resp["decision"],
            },
            gcfg,
            explicit_state=explicit_state,
        )
        return resp

    # Pure deterministic mode without LLM
    if mode == "deterministic":
        plain_summary, impact, next_step = _fallback_plain_summary(desc)
        denial_count = _record_pending_and_denial(
            conv_id, input_hash, desc, plain_summary, explicit_state=explicit_state, turn_count=turn_count
        )
        resp = _format_ask_in_chat_deny(
            plain_summary,
            impact,
            next_step,
            denial_count=denial_count,
            max_denials=int(gcfg.get("maxDenialsPerTurn", 3)),
        )
        _record_audit(
            {
                "ts": time.time(),
                "conv_id": conv_id,
                "layer": "L1_deterministic_ask",
                "tool": desc["name"],
                "target": desc["display_target"],
                "decision": resp["decision"],
                "denial_count": denial_count,
            },
            gcfg,
            explicit_state=explicit_state,
        )
        return resp

    # --- Layer 2: Lightweight HTTP LLM Reviewer ---
    if not llm_status["ready"]:
        note = (
            f"当前尚未配置 Guardian 的 {llm_status['provider']} API Key（可运行 setup_guardian.py 配置），"
            "已先转交用户口头确认。"
        )
        resp, layer = _handle_fallback_error(
            desc, gcfg, conv_id, input_hash, note, explicit_state=explicit_state, turn_count=turn_count
        )
        _record_audit(
            {
                "ts": time.time(),
                "conv_id": conv_id,
                "layer": layer,
                "tool": desc["name"],
                "target": desc["display_target"],
                "decision": resp["decision"],
                "error": f"missing_api_key:{llm_status['provider']}",
            },
            gcfg,
            explicit_state=explicit_state,
        )
        return resp

    user_messages = extract_recent_user_messages(
        payload.get("transcriptPath"),
        payload.get("lastUserInput"),
        max_turns=int(gcfg.get("maxRecentUserTurns", 6)),
    )
    try:
        review = review_with_llm(
            user_messages,
            desc,
            gcfg,
            pending_summary=pending_summary if is_reply_turn else "",
            recent_pending=recent_pending if recent_pending else None,
        )
    except (urllib.error.URLError, TimeoutError, ValueError, RuntimeError, OSError) as exc:
        note = f"Guardian 评审接口调用失败（{type(exc).__name__}），已按安全策略转交用户确认。"
        resp, layer = _handle_fallback_error(
            desc, gcfg, conv_id, input_hash, note, explicit_state=explicit_state, turn_count=turn_count
        )
        _record_audit(
            {
                "ts": time.time(),
                "conv_id": conv_id,
                "layer": layer,
                "tool": desc["name"],
                "target": desc["display_target"],
                "decision": resp["decision"],
                "error": f"{type(exc).__name__}: {exc}",
            },
            gcfg,
            explicit_state=explicit_state,
        )
        return resp

    verdict = review["verdict"]
    if verdict == "approve":
        if pending_entry:
            _clear_pending(conv_id, desc["fingerprint"], explicit_state=explicit_state)
        cache_key = desc["fingerprint"] if (review["scope"] == "once" or desc["is_self_protected"]) else desc["scope_key"]
        _cache_approval(conv_id, cache_key, desc["display_target"], ttl, explicit_state=explicit_state)
        resp = _format_approve_response(gcfg, desc["overrides"])
        _record_audit(
            {
                "ts": time.time(),
                "conv_id": conv_id,
                "layer": "L2_llm_approve",
                "scope": review["scope"],
                "tool": desc["name"],
                "target": desc["display_target"],
                "decision": resp["decision"],
                "reason": review["reason"],
            },
            gcfg,
            explicit_state=explicit_state,
        )
        return resp

    if verdict == "hard_deny":
        reason_text = review["plain_summary"] or review["reason"] or "评审认为该操作存在高危风险"
        if gcfg.get("redlineAction", "deny") == "force_ask":
            resp = {"decision": "force_ask", "reason": f"【高危拦截】{reason_text}"}
        else:
            resp = {
                "decision": "deny",
                "reason": f"【Guardian 高危拦截】{reason_text}\n请不要重试，直接向用户用大白话说明情况。",
            }
        _record_audit(
            {
                "ts": time.time(),
                "conv_id": conv_id,
                "layer": "L2_llm_hard_deny",
                "tool": desc["name"],
                "target": desc["display_target"],
                "decision": resp["decision"],
                "reason": review["reason"],
            },
            gcfg,
            explicit_state=explicit_state,
        )
        return resp

    # ask_in_chat
    fb_summary, fb_impact, fb_next = _fallback_plain_summary(desc)
    plain_summary = review["plain_summary"] or fb_summary
    impact = review["impact"] or fb_impact
    next_step = review["next_step"] or fb_next
    denial_count = _record_pending_and_denial(
        conv_id, input_hash, desc, plain_summary, explicit_state=explicit_state, turn_count=turn_count
    )
    resp = _format_ask_in_chat_deny(
        plain_summary,
        impact,
        next_step,
        denial_count=denial_count,
        max_denials=int(gcfg.get("maxDenialsPerTurn", 3)),
    )
    _record_audit(
        {
            "ts": time.time(),
            "conv_id": conv_id,
            "layer": "L2_llm_ask_in_chat",
            "tool": desc["name"],
            "target": desc["display_target"],
            "decision": resp["decision"],
            "denial_count": denial_count,
            "reason": review["reason"],
        },
        gcfg,
        explicit_state=explicit_state,
    )
    return resp
