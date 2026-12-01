#!/usr/bin/env python
"""Antigravity lifecycle hook entry point."""
import json
import sys

sys.dont_write_bytecode = True
from runner.dispatch import state_dir
from runner.monitor import record_conversation_focus, record_hook_post_tool_use, record_hook_pre_tool_use
from runner.plugin_config import load_config
from runner.policy import pre_tool_use
from runner.task_state import Tasks


def _safe_track(callback, *args):
    try:
        callback(*args)
    except Exception:
        pass


def handle(event, payload):
    if not isinstance(payload, dict):
        raise ValueError('expected an event object')
    config, _ = load_config()
    shared = state_dir(config['codex']['stateDir'] or None)
    if event == 'SessionStart':
        _safe_track(record_conversation_focus, shared, payload)
        return {}
    if event == 'PreToolUse':
        _safe_track(record_hook_pre_tool_use, shared, payload)
        return pre_tool_use(payload, config)
    if event in {'PostToolUse', 'Stop'}:
        if event == 'Stop':
            _safe_track(record_conversation_focus, shared, payload)
            return Tasks().stop(payload, config['continuousExecution'], shared)
        _safe_track(record_hook_post_tool_use, shared, payload)
        Tasks().post(payload, shared)
    return {}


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
