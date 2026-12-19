#!/usr/bin/env python
"""Antigravity lifecycle hook entry point (session attribution + read-only tool approve + Guardian)."""
import json
import sys

sys.dont_write_bytecode = True
from runner.bridge_store import get_session, match_antigravity_project_id, upsert_project, upsert_session
from runner.dispatch import state_dir
from runner.guardian import evaluate_pre_tool_use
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
        status='ok',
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
    call_name = str((payload.get('toolCall') or {}).get('name') or '')
    conv_id = panel_conversation_id(payload.get('conversationId'))
    sess = None
    if conv_id:
        try:
            sess = get_session('antigravity', conv_id, explicit_dir=bridge_state or None)
        except Exception:
            sess = None
    is_plugin_call = (
        call_name == 'call_mcp_tool'
        or 'codex' in call_name
        or 'antigravity-efficiency' in call_name
    )
    if is_plugin_call:
        _safe_track(record_hook_pre_tool_use, shared, payload)
        if not (sess and sess.get('parent_host') == 'codex'):
            _safe_track(_record_bridge_context, payload, bridge_state)
    delegated_workdir = (
        str(sess.get('workdir') or '')
        if (sess and sess.get('parent_host') == 'codex')
        else ''
    )
    policy_result = pre_tool_use(payload, config, delegated_workdir=delegated_workdir)
    overrides = policy_result.get('permissionOverrides') if isinstance(policy_result, dict) else None
    if (
        policy_result.get('decision') == 'auto_approve'
        and isinstance(overrides, list)
        and overrides
        and all(isinstance(item, str) and item.startswith('mcp(') for item in overrides)
    ):
        return policy_result
    guardian_cfg = config.get('guardian') or {}
    if guardian_cfg.get('enabled', False):
        return evaluate_pre_tool_use(payload, config, delegated_workdir=delegated_workdir)
    return policy_result


def _fail_closed_response():
    return {
        'decision': 'deny',
        'reason': (
            '【审批网关异常】插件内部发生异常，已按安全策略暂停本次操作。'
            '请不要重试，先用大白话向用户说明准备执行的操作并等待确认。'
        ),
    }


def _guardian_wants_fail_closed():
    try:
        cfg, _ = load_config()
        gcfg = cfg.get('guardian') or {}
        return bool(gcfg.get('enabled', False)) and gcfg.get('onError', 'ask_in_chat') != 'allow'
    except Exception:
        return False


def main():
    event = sys.argv[1] if len(sys.argv) == 2 else ''
    try:
        result = handle(event, json.loads(sys.stdin.buffer.read(262145).decode('utf-8')))
    except Exception:
        if event == 'PreToolUse':
            result = _fail_closed_response() if _guardian_wants_fail_closed() else {'decision': 'allow'}
        else:
            result = {}
    sys.stdout.write(json.dumps(result, ensure_ascii=True) + '\n')
    sys.stdout.flush()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
