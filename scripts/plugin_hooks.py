#!/usr/bin/env python
"""Antigravity lifecycle hook entry point."""
import json
import sys

sys.dont_write_bytecode = True
from runner.dispatch import state_dir
from runner.monitor import record_hook_pre_tool_use, record_push_note
from runner.push_note import explain_push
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
    if event == 'PreToolUse':
        _safe_track(record_hook_pre_tool_use, shared, payload)
        result = pre_tool_use(payload, config)
        call = payload.get('toolCall')
        if (config['approvalAssist']['enabled'] and isinstance(call, dict)
                and call.get('name') == 'run_command' and isinstance(call.get('args'), dict)
                and result == {'decision': 'allow'}):
            args = call['args']
            line = args.get('CommandLine', args.get('command'))
            note = explain_push(line, args.get('BypassSandbox') is True or payload.get('BypassSandbox') is True)
            if note:
                _safe_track(record_push_note, shared, payload, note)
                # This field is explanatory only: no change in decision or permissions.
                result['reason'] = note['title'] + '：' + note['text']
        return result
    limits = config['continuousExecution']
    if limits['enabled']:
        if event == 'Stop':
            return Tasks().stop(payload, limits, shared)
        if event == 'PostToolUse':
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
