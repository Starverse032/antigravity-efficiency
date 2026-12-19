#!/usr/bin/env python
"""Official Antigravity Plugin Sidecar for Codex <-> Antigravity Desktop sync."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request

sys.dont_write_bytecode = True
PLUGIN_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = PLUGIN_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from runner.bridge_store import (  # noqa: E402
    claim_next_job,
    complete_job,
    match_antigravity_project_id,
    upsert_project,
    upsert_session,
    write_heartbeat,
)


def find_agentapi() -> str | None:
    found = shutil.which("agentapi")
    if found:
        return found
    candidates = [
        Path.home() / ".gemini" / "antigravity" / "bin" / ("agentapi.bat" if os.name == "nt" else "agentapi"),
        Path.home() / ".gemini" / "antigravity" / "bin" / "agentapi",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return None


def _ls_config() -> tuple[str, str]:
    addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    token = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    return addr, token


def call_conversation_service(method: str, payload: dict, *, timeout_s: float = 15.0) -> dict:
    addr, token = _ls_config()
    if not addr or not token:
        raise RuntimeError("ANTIGRAVITY_LS_ADDRESS or ANTIGRAVITY_CSRF_TOKEN not available")
    url = f"http://{addr}/product.v1.ConversationService/{method}"
    body = json.dumps(payload or {}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": token,
        },
        method="POST",
    )
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=timeout_s) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "replace")[:400]
        except OSError:
            pass
        raise RuntimeError(f"ConversationService/{method} HTTP {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"ConversationService/{method} connection failed: {exc.reason}") from exc


def run_agentapi(args: list[str], *, timeout_s: float = 30.0) -> str:
    exe = find_agentapi()
    if not exe:
        raise RuntimeError("agentapi CLI not found")
    kwargs: dict = {
        "stdin": subprocess.DEVNULL,
        "capture_output": True,
        "timeout": timeout_s,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.run([exe, *args], **kwargs)
    stdout = proc.stdout.decode("utf-8", "replace").strip()
    stderr = proc.stderr.decode("utf-8", "replace").strip()
    if proc.returncode != 0:
        raise RuntimeError(f"agentapi failed (exit {proc.returncode}): {stderr or stdout}")
    return stdout


def _handle_create_conversation(payload: dict, bridge_dir: str | None) -> dict:
    prompt_text = str(payload.get("prompt") or payload.get("task") or "").strip()
    if not prompt_text:
        raise ValueError("prompt is required")
    workdir = str(payload.get("workdir") or "").strip()
    title = str(payload.get("title") or "").strip()
    model = str(payload.get("model") or "").strip()
    project_id = str(payload.get("project_id") or "").strip()
    if not project_id and workdir:
        project_id = match_antigravity_project_id(workdir, explicit_dir=bridge_dir)
    tags = payload.get("tags") if isinstance(payload.get("tags"), list) else ["codex-subagent"]
    if "codex-subagent" not in tags:
        tags = [*tags, "codex-subagent"]

    addr, token = _ls_config()
    conv: dict = {}
    if addr and token:
        req_body: dict = {
            "prompt": [{"text": prompt_text}],
            "tags": tags,
        }
        if project_id:
            req_body["projectId"] = project_id
        if title:
            req_body["title"] = title
        if model:
            req_body["model"] = model
        resp = call_conversation_service("CreateConversation", req_body)
        conv = resp.get("conversation") if isinstance(resp.get("conversation"), dict) else {}
    else:
        cmd = ["new-conversation"]
        if model:
            cmd.append(f"--model={model}")
        if title:
            cmd.append(f"--title={title}")
        cmd.extend(["--", prompt_text])
        out = run_agentapi(cmd)
        try:
            parsed = json.loads(out)
            conv = parsed.get("conversation") if isinstance(parsed.get("conversation"), dict) else parsed
        except ValueError:
            conv = {"id": out.strip().splitlines()[-1] if out.strip() else ""}

    conv_id = str(conv.get("id") or conv.get("conversationId") or "").strip()
    if not conv_id:
        raise RuntimeError("CreateConversation did not return a conversation id")

    sync_desktop = bool(payload.get("sync_desktop", False))
    desktop_synced = True
    if not sync_desktop and addr and token:
        try:
            call_conversation_service(
                "UpdateConversation",
                {"conversationId": conv_id, "annotations": {"archived": True}},
            )
            desktop_synced = False
        except Exception:
            desktop_synced = True

    if workdir:
        upsert_project(
            workdir,
            antigravity_project_id=project_id,
            explicit_dir=bridge_dir,
        )
    upsert_session(
        "antigravity",
        conv_id,
        parent_host=str(payload.get("parent_host") or "codex"),
        parent_session_id=str(payload.get("parent_session_id") or ""),
        workdir=workdir,
        lane=str(payload.get("lane") or ""),
        title=title or str((conv.get("annotations") or {}).get("title") or ""),
        status="running",
        backend="desktop-sidecar",
        run_dir=str(payload.get("run_dir") or ""),
        model=model,
        explicit_dir=bridge_dir,
    )
    return {
        "conversation_id": conv_id,
        "project_id": project_id,
        "conversation": conv,
        "desktop_synced": desktop_synced,
    }


def _handle_send_message(payload: dict, bridge_dir: str | None) -> dict:
    conv_id = str(payload.get("conversation_id") or "").strip()
    prompt_text = str(payload.get("prompt") or payload.get("task") or "").strip()
    if not conv_id or not prompt_text:
        raise ValueError("conversation_id and prompt are required")
    model = str(payload.get("model") or "").strip()
    sync_req = payload.get("sync_desktop")
    effective_sync = True if sync_req is None else bool(sync_req)
    cmd = ["send-message", "--as-user"]
    if model:
        cmd.append(f"--model={model}")
    cmd.extend([conv_id, prompt_text])
    output = run_agentapi(cmd)
    addr, token = _ls_config()
    if effective_sync and addr and token:
        try:
            call_conversation_service(
                "UpdateConversation",
                {"conversationId": conv_id, "annotations": {"archived": False}},
            )
        except Exception:
            pass
    upsert_session(
        "antigravity",
        conv_id,
        parent_host=str(payload.get("parent_host") or "codex"),
        parent_session_id=str(payload.get("parent_session_id") or ""),
        workdir=str(payload.get("workdir") or ""),
        status="running",
        backend="desktop-sidecar",
        run_dir=str(payload.get("run_dir") or ""),
        model=model,
        explicit_dir=bridge_dir,
    )
    return {
        "conversation_id": conv_id,
        "sent": True,
        "output": output,
        "desktop_synced": effective_sync,
    }


def _handle_set_desktop_sync(payload: dict, _bridge_dir: str | None) -> dict:
    conv_id = str(payload.get("conversation_id") or "").strip()
    if not conv_id:
        raise ValueError("conversation_id is required")
    synced = bool(payload.get("synced", True))
    archived = not synced
    resp = call_conversation_service(
        "UpdateConversation",
        {"conversationId": conv_id, "annotations": {"archived": archived}},
    )
    return {
        "conversation_id": conv_id,
        "desktop_synced": synced,
        "archived": archived,
        "conversation": resp,
    }


def _handle_get_conversation(payload: dict) -> dict:
    conv_id = str(payload.get("conversation_id") or "").strip()
    if not conv_id:
        raise ValueError("conversation_id is required")
    addr, token = _ls_config()
    if addr and token:
        resp = call_conversation_service("GetConversation", {"conversationId": conv_id})
        conv = resp.get("conversation") if isinstance(resp.get("conversation"), dict) else resp
        return {"conversation_id": conv_id, "conversation": conv}
    out = run_agentapi(["get-conversation-metadata", conv_id])
    return {"conversation_id": conv_id, "conversation": json.loads(out)}


def _handle_list_conversations(payload: dict) -> dict:
    req_body: dict = {"pageSize": int(payload.get("page_size") or 20)}
    if payload.get("project_id"):
        req_body["projectId"] = str(payload["project_id"])
    if payload.get("include_archived"):
        req_body["includeArchived"] = True
    if payload.get("tags"):
        req_body["tags"] = list(payload["tags"])
    return call_conversation_service("ListConversations", req_body)


def _execute_claimed_job(job: dict, bridge_dir: str | None = None) -> None:
    action = job["action"]
    payload = job.get("payload") or {}
    try:
        if action == "ping":
            result = {"ok": True}
        elif action == "create_conversation":
            result = _handle_create_conversation(payload, bridge_dir)
        elif action == "send_message":
            result = _handle_send_message(payload, bridge_dir)
        elif action == "set_desktop_sync":
            result = _handle_set_desktop_sync(payload, bridge_dir)
        elif action == "get_conversation":
            result = _handle_get_conversation(payload)
        elif action == "list_conversations":
            result = _handle_list_conversations(payload)
        else:
            raise ValueError(f"unsupported bridge action: {action}")
        complete_job(job["job_id"], result=result, explicit_dir=bridge_dir)
    except Exception as exc:
        complete_job(job["job_id"], error=f"{type(exc).__name__}: {exc}", explicit_dir=bridge_dir)


def process_one_job(bridge_dir: str | None = None) -> bool:
    job = claim_next_job("antigravity", explicit_dir=bridge_dir)
    if job is None:
        return False
    _execute_claimed_job(job, bridge_dir)
    return True


def capabilities_snapshot() -> dict:
    addr, token = _ls_config()
    return {
        "conversation_service": bool(addr and token),
        "agentapi": bool(find_agentapi()),
        "version": "5.0.0-preview.1",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="Process pending jobs once and exit")
    parser.add_argument("--poll-interval", type=float, default=0.35)
    parser.add_argument("--bridge-dir", default=None)
    args = parser.parse_args(argv)

    stop = False

    def _stop(_sig, _frame):
        nonlocal stop
        stop = True

    signal.signal(signal.SIGINT, _stop)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _stop)

    last_hb = 0.0
    if args.once:
        while not stop:
            now = time.monotonic()
            if now - last_hb >= 3.0:
                try:
                    write_heartbeat(
                        "antigravity-desktop-sidecar",
                        capabilities_snapshot(),
                        explicit_dir=args.bridge_dir,
                    )
                except Exception:
                    pass
                last_hb = now
            if not process_one_job(args.bridge_dir):
                break
        return 0

    max_workers = 6
    in_flight = set()
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        while not stop:
            now = time.monotonic()
            if now - last_hb >= 3.0:
                try:
                    write_heartbeat(
                        "antigravity-desktop-sidecar",
                        capabilities_snapshot(),
                        explicit_dir=args.bridge_dir,
                    )
                except Exception:
                    pass
                last_hb = now
            in_flight = {f for f in in_flight if not f.done()}
            did_work = False
            while not stop and len(in_flight) < max_workers:
                job = claim_next_job("antigravity", explicit_dir=args.bridge_dir)
                if job is None:
                    break
                in_flight.add(executor.submit(_execute_claimed_job, job, args.bridge_dir))
                did_work = True
            if not did_work:
                time.sleep(max(0.05, args.poll_interval))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
