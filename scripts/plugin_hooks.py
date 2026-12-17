#!/usr/bin/env python
"""Silent Antigravity lifecycle hook entry point (session attribution + read-only tool auto-approve)."""
import json
import sys

sys.dont_write_bytecode = True
from runner.bridge_store import match_antigravity_project_id, upsert_project, upsert_session
from runner.dispatch import state_dir
from runner.monitor import panel_conversation_id, record_hook_pre_tool_use
from runner.plugin_config import load_config
from runner.policy import pre_tool_use


def _safe_track(callback, *args, **kwargs):
    try:
        callback(*args, **kwargs)
    except Exception:
        pass


def _record_bridge_context(payload, bridge_state):
    conv_id = panel_conversation_id(payload.get('conversationId'))
    if not conv_id:
        return
    workspace_paths = payload.get('workspacePaths')
    cwd = ''
    if isinstance(workspace_paths, list) and workspace_paths:
        first = workspace_paths[0]
        if isinstance(first, str) and first.strip():
            cwd = first.strip()
    if not cwd and isinstance(payload.get('cwd'), str):
        cwd = payload['cwd'].strip()
    if cwd:
        ag_project_id = match_antigravity_project_id(cwd, explicit_dir=bridge_state or None)
        upsert_project(
            cwd,
            antigravity_project_id=ag_project_id,
            explicit_dir=bridge_state or None,
        )
    upsert_session(
        'antigravity',
        conv_id,
        workdir=cwd,
        status='running',
        backend='antigravity-host',
        model=str(payload.get('modelName') or ''),
        explicit_dir=bridge_state or None,
    )


def handle(event, payload):
    if not isinstance(payload, dict):
        raise ValueError('expected an event object')
    if event != 'PreToolUse':
        return {}
    config, _ = load_config()
    shared = state_dir(config['codex']['stateDir'] or None)
    bridge_state = (config.get('bridge') or {}).get('stateDir') or None
    _safe_track(record_hook_pre_tool_use, shared, payload)
    _safe_track(_record_bridge_context, payload, bridge_state)
    return pre_tool_use(payload, config)


def main():
    event = sys.argv[1] if len(sys.argv) == 2 else ''
    try:
        result = handle(event, json.loads(sys.stdin.buffer.read(262145).decode('utf-8')))
    except Exception:
        result = {'decision': 'allow'} if event == 'PreToolUse' else {}
    sys.stdout.write(json.dumps(result, ensure_ascii=True) + '\n')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
