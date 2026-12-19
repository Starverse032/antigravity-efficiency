"""Unit tests for the pure-stdlib `codex app-server --stdio` backend."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
from runner.backends import (  # noqa: E402
    app_server_backend,
    app_server_command,
    inspect_app_server_turn,
    set_app_server_thread_desktop_sync,
)

FAKE_APP_SERVER = r'''
import json, sys, time

mode = sys.argv[1] if len(sys.argv) > 1 else "ok"
thread_id = "01a2842c-0000-7000-8000-000000000001"
turn_id = "turn-1"
log_path = sys.argv[2] if len(sys.argv) > 2 else ""
busy_attempts = 0
unsubscribed = False
named = ""
approval_reply = None

def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()

def record(obj):
    if log_path:
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(obj, ensure_ascii=False) + "\n")

for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    record(msg)
    method = msg.get("method")
    mid = msg.get("id")
    params = msg.get("params") or {}
    if mid is not None and not method:
        approval_reply = msg.get("result")
        continue
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": mid, "result": {"userAgent": "fake/1.0"}})
    elif method == "initialized":
        continue
    elif method == "thread/start":
        send({
            "jsonrpc": "2.0",
            "id": mid,
            "result": {"thread": {"id": thread_id, "source": "vscode", "historyMode": "paginated"}},
        })
    elif method == "thread/resume":
        if mode == "busy_then_ok" and busy_attempts == 0:
            busy_attempts += 1
            send({
                "jsonrpc": "2.0",
                "id": mid,
                "error": {"code": -32600, "message": f"thread {params.get('threadId')} already has an active writer"},
            })
        else:
            thread_id = params.get("threadId") or thread_id
            send({"jsonrpc": "2.0", "id": mid, "result": {"thread": {"id": thread_id}}})
    elif method == "thread/name/set":
        named = params.get("name") or ""
        send({"jsonrpc": "2.0", "id": mid, "result": {}})
    elif method == "turn/start":
        send({"jsonrpc": "2.0", "id": mid, "result": {"turn": {"id": turn_id, "status": "inProgress"}}})
        if mode == "approval":
            send({
                "jsonrpc": "2.0",
                "id": 9001,
                "method": "item/commandExecution/requestApproval",
                "params": {"command": "echo hi"},
            })
            # Wait briefly for client response
            continue
        elif mode == "cancel":
            continue
        else:
            send({
                "jsonrpc": "2.0",
                "method": "item/completed",
                "params": {
                    "item": {
                        "id": "item-1",
                        "type": "fileChange",
                        "status": "completed",
                        "changes": [{"path": "demo.py", "kind": "update"}],
                    }
                },
            })
            send({
                "jsonrpc": "2.0",
                "method": "item/completed",
                "params": {"item": {"id": "item-2", "type": "agentMessage", "text": "APP_SERVER_OK"}},
            })
            send({
                "jsonrpc": "2.0",
                "method": "thread/tokenUsage/updated",
                "params": {"tokenUsage": {"last": {"inputTokens": 12, "outputTokens": 7}}},
            })
            send({
                "jsonrpc": "2.0",
                "method": "turn/completed",
                "params": {"turn": {"id": turn_id, "status": "completed"}},
            })
    elif method == "turn/interrupt":
        send({"jsonrpc": "2.0", "id": mid, "result": {}})
        send({
            "jsonrpc": "2.0",
            "method": "turn/completed",
            "params": {"turn": {"id": turn_id, "status": "interrupted"}},
        })
    elif method == "thread/read":
        send({
            "jsonrpc": "2.0",
            "id": mid,
            "result": {
                "thread": {
                    "id": thread_id,
                    "turns": [{"id": turn_id, "status": "completed", "items": []}],
                }
            },
        })
    elif method in ("thread/archive", "thread/unarchive"):
        send({"jsonrpc": "2.0", "id": mid, "result": {}})
    elif method == "thread/unsubscribe":
        unsubscribed = True
        send({"jsonrpc": "2.0", "id": mid, "result": {}})

if mid is None and mode == "approval":
    pass
'''

FAKE_APP_SERVER_APPROVAL_TAIL = r'''
import json, sys

def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()

for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    method = msg.get("method")
    mid = msg.get("id")
    if mid is not None and not method:
        # Got approval decision back! Finish turn now.
        assert msg.get("result") == {"decision": "decline"}, msg
        send({
            "jsonrpc": "2.0",
            "method": "item/completed",
            "params": {"item": {"id": "item-a", "type": "agentMessage", "text": "DECLINED_SAFELY"}},
        })
        send({
            "jsonrpc": "2.0",
            "method": "turn/completed",
            "params": {"turn": {"id": "turn-a", "status": "completed"}},
        })
    elif method == "initialize":
        send({"jsonrpc": "2.0", "id": mid, "result": {"userAgent": "fake/1.0"}})
    elif method == "thread/start":
        send({"jsonrpc": "2.0", "id": mid, "result": {"thread": {"id": "01a2842c-0000-7000-8000-000000000002"}}})
    elif method == "thread/name/set":
        send({"jsonrpc": "2.0", "id": mid, "result": {}})
    elif method == "turn/start":
        send({"jsonrpc": "2.0", "id": mid, "result": {"turn": {"id": "turn-a", "status": "inProgress"}}})
        send({
            "jsonrpc": "2.0",
            "id": 77,
            "method": "item/commandExecution/requestApproval",
            "params": {"command": "rm -rf /"},
        })
    elif method == "thread/unsubscribe":
        send({"jsonrpc": "2.0", "id": mid, "result": {}})
'''


class AppServerBackendTests(unittest.TestCase):
    def setUp(self):
        self.scratch = ROOT / 'tests' / '.work'
        self.scratch.mkdir(exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=self.scratch)
        self.base = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_app_server_command_and_new_thread_execution(self):
        with patch('runner.backends.find_codex', return_value=Path(sys.executable)):
            argv = app_server_command({'config': ['model_reasoning_effort="low"']})
        self.assertEqual(argv, [sys.executable, 'app-server', '-c', 'model_reasoning_effort="low"', '--stdio'])

        fixture = self.base / 'fake_app_server.py'
        fixture.write_text(FAKE_APP_SERVER, encoding='utf-8')
        rpc_log = self.base / 'rpc.jsonl'
        run = self.base / 'run-ok'
        run.mkdir()
        req = {
            'run_dir': str(run),
            'workdir': str(self.base),
            'backend': 'app_server',
            'sandbox': 'workspace-write',
            'approval': 'never',
            'lane': 'review',
            'add_dirs': [],
            'input_images': [],
            'config': [],
            'ephemeral': False,
        }
        with patch('runner.backends.app_server_command', return_value=[sys.executable, '-B', str(fixture), 'ok', str(rpc_log)]):
            state = app_server_backend(req, run, prompt='# Inspect repo\nLine 2')

        self.assertEqual(state['status'], 'completed')
        self.assertEqual(state['thread_id'], '01a2842c-0000-7000-8000-000000000001')
        self.assertEqual(state['turn_id'], 'turn-1')
        self.assertEqual(state['final_message'], 'APP_SERVER_OK')
        self.assertEqual(state['changed_files'], ['demo.py'])
        self.assertEqual(state['usage'], {'input_tokens': 12, 'output_tokens': 7})
        self.assertEqual((run / 'last-message.md').read_text(encoding='utf-8'), 'APP_SERVER_OK')
        self.assertTrue((run / 'events.jsonl').is_file())

        sent = [json.loads(line) for line in rpc_log.read_text(encoding='utf-8').splitlines()]
        methods = [row.get('method') for row in sent]
        self.assertEqual(methods, ['initialize', 'initialized', 'thread/start', 'thread/name/set', 'turn/start', 'thread/archive', 'thread/unsubscribe'])
        self.assertFalse(state['desktop_synced'])
        start_params = next(r['params'] for r in sent if r.get('method') == 'thread/start')
        self.assertEqual(start_params['threadSource'], 'user')
        self.assertEqual(start_params['sandbox'], 'workspace-write')
        self.assertEqual(start_params['approvalPolicy'], 'never')
        name_params = next(r['params'] for r in sent if r.get('method') == 'thread/name/set')
        self.assertEqual(name_params['name'], '[review] Inspect repo')

    def test_unexpected_server_approval_is_declined_safely(self):
        fixture = self.base / 'fake_approval.py'
        fixture.write_text(FAKE_APP_SERVER_APPROVAL_TAIL, encoding='utf-8')
        run = self.base / 'run-approval'
        run.mkdir()
        req = {
            'run_dir': str(run),
            'workdir': str(self.base),
            'backend': 'app_server',
            'sandbox': 'workspace-write',
            'approval': 'never',
            'add_dirs': [],
            'input_images': [],
            'config': [],
        }
        with patch('runner.backends.app_server_command', return_value=[sys.executable, '-B', str(fixture)]):
            state = app_server_backend(req, run, prompt='Test approval decline')
        self.assertEqual(state['status'], 'completed')
        self.assertEqual(state['final_message'], 'DECLINED_SAFELY')
        self.assertTrue(any('item/commandExecution/requestApproval' in w for w in state['warnings']))

    def test_resume_busy_retry_and_cancel_interrupt(self):
        fixture = self.base / 'fake_app_server.py'
        fixture.write_text(FAKE_APP_SERVER, encoding='utf-8')
        rpc_log = self.base / 'rpc-busy.jsonl'
        run = self.base / 'run-busy'
        run.mkdir()
        req = {
            'run_dir': str(run),
            'workdir': str(self.base),
            'backend': 'app_server',
            'sandbox': 'workspace-write',
            'approval': 'never',
            'resume': '01a2842c-0000-7000-8000-000000000099',
            'add_dirs': [],
            'input_images': [],
            'config': [],
        }
        with patch('runner.backends.app_server_command', return_value=[sys.executable, '-B', str(fixture), 'busy_then_ok', str(rpc_log)]), \
             patch('runner.backends.time.sleep'):
            state = app_server_backend(req, run, prompt='Continue work')
        self.assertEqual(state['status'], 'completed')
        self.assertEqual(state['thread_id'], '01a2842c-0000-7000-8000-000000000099')
        self.assertTrue(state['desktop_synced'])
        resume_sent = [json.loads(line).get('method') for line in rpc_log.read_text(encoding='utf-8').splitlines()]
        self.assertIn('thread/unarchive', resume_sent)
        self.assertNotIn('thread/archive', resume_sent)

        # Manual toggle helper
        with patch('runner.backends._AppServerClient') as mock_cls:
            inst = mock_cls.return_value
            res_sync = set_app_server_thread_desktop_sync('codex.exe', self.base, 't1', True)
            self.assertTrue(res_sync['desktop_synced'])
            self.assertFalse(res_sync['archived'])
            inst.request.assert_any_call('thread/unarchive', {'threadId': 't1'}, timeout=15)
            res_hide = set_app_server_thread_desktop_sync('codex.exe', self.base, 't1', False)
            self.assertFalse(res_hide['desktop_synced'])
            self.assertTrue(res_hide['archived'])
            inst.request.assert_any_call('thread/archive', {'threadId': 't1'}, timeout=15)

        # Cancel flow
        run_cancel = self.base / 'run-cancel'
        run_cancel.mkdir()
        rpc_cancel = self.base / 'rpc-cancel.jsonl'
        req_cancel = {**req, 'run_dir': str(run_cancel), 'resume': ''}

        orig_save = __import__('runner.backends', fromlist=['save_progress']).save_progress

        def trigger_cancel(r, st, phase, action='', *, event=True):
            orig_save(r, st, phase, action, event=event)
            if phase == 'running' and st.get('turn_id'):
                (r / 'cancel.request').write_text('stop', encoding='utf-8')

        with patch('runner.backends.app_server_command', return_value=[sys.executable, '-B', str(fixture), 'cancel', str(rpc_cancel)]), \
             patch('runner.backends.save_progress', side_effect=trigger_cancel):
            c_state = app_server_backend(req_cancel, run_cancel, prompt='Cancel me')
        self.assertEqual(c_state['status'], 'interrupted')

        # inspect_app_server_turn
        with patch('runner.backends._AppServerClient') as mock_cls:
            inst = mock_cls.return_value
            inst.request.side_effect = [
                {'userAgent': 'fake'},
                {'thread': {'id': 't1', 'turns': [{'id': 'turn-1', 'status': 'completed'}]}},
            ]
            self.assertEqual(inspect_app_server_turn('codex.exe', self.base, 't1', 'turn-1'), 'completed')
            inst.close.assert_called_once()


if __name__ == '__main__':
    unittest.main()
