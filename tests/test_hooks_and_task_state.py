import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
from plugin_hooks import handle
from runner.bridge_store import get_project, get_session, upsert_session


class SilentHookTests(unittest.TestCase):
    def setUp(self):
        scratch = ROOT / 'tests/.work'
        scratch.mkdir(exist_ok=True)
        self.directory = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)

    def test_pre_tool_use_records_bridge_context_silently(self):
        repo = self.root / 'repo'
        repo.mkdir()
        payload = {
            'conversationId': 'ag-conv-100',
            'workspacePaths': [str(repo)],
            'modelName': 'gemini-4-neon-high',
            'toolCall': {
                'name': 'call_mcp_tool',
                'args': {
                    'ServerName': 'antigravity-efficiency_codex',
                    'ToolName': 'codex_read_session',
                    'Arguments': {'thread_id': 'thread-1'},
                },
            },
        }
        env = {
            'CODEX_SUBAGENT_STATE_DIR': str(self.root / 'state'),
            'AGENT_BRIDGE_DIR': str(self.root / 'bridge'),
            'CODEX_SUBAGENT_PLUGIN_CONFIG': str(self.root / 'absent.json'),
        }
        with patch.dict(os.environ, env):
            result = handle('PreToolUse', payload)
            self.assertEqual(result['decision'], 'auto_approve')
            self.assertEqual(
                result['permissionOverrides'],
                ['mcp(antigravity-efficiency_codex/codex_read_session)'],
            )
            self.assertNotIn('reason', result)
            proj = get_project(repo)
            self.assertIsNotNone(proj)
            sess = get_session('antigravity', 'ag-conv-100')
            self.assertIsNotNone(sess)
            self.assertEqual(sess['status'], 'ok')
            self.assertEqual(sess['model'], 'gemini-4-neon-high')

    def test_delegated_subagent_file_writes_auto_approved_in_workdir_only(self):
        repo = self.root / 'delegated_repo'
        repo.mkdir()
        other = self.root / 'delegated_repo2'
        other.mkdir()
        env = {
            'CODEX_SUBAGENT_STATE_DIR': str(self.root / 'state'),
            'AGENT_BRIDGE_DIR': str(self.root / 'bridge'),
            'CODEX_SUBAGENT_PLUGIN_CONFIG': str(self.root / 'absent.json'),
        }
        with patch.dict(os.environ, env):
            upsert_session(
                'antigravity',
                'ag-delegated-1',
                parent_host='codex',
                parent_session_id='cx-parent-1',
                workdir=str(repo),
                status='running',
                backend='desktop-sidecar',
            )
            ok_res = handle('PreToolUse', {
                'conversationId': 'ag-delegated-1',
                'toolCall': {'name': 'write_file', 'args': {'Path': str(repo / 'lab.py')}},
            })
            self.assertEqual(ok_res['decision'], 'auto_approve')
            self.assertTrue(any(str((repo / 'lab.py').resolve()) in x for x in ok_res['permissionOverrides']))

            block_res = handle('PreToolUse', {
                'conversationId': 'ag-delegated-1',
                'toolCall': {'name': 'write_file', 'args': {'Path': str(other / 'evil.py')}},
            })
            self.assertEqual(block_res, {'decision': 'allow'})

            sess = get_session('antigravity', 'ag-delegated-1')
            self.assertEqual(sess['backend'], 'desktop-sidecar')

    def test_non_pre_tool_use_events_are_noop(self):
        self.assertEqual(handle('Stop', {'conversationId': 'ag-1'}), {})
        self.assertEqual(handle('PostToolUse', {'conversationId': 'ag-1'}), {})

    def test_hook_stdin_bad_payload_fails_open(self):
        command = [sys.executable, '-B', str(ROOT / 'scripts/plugin_hooks.py')]
        env = {
            **os.environ,
            'CODEX_SUBAGENT_STATE_DIR': str(self.root / 'hook'),
            'AGENT_BRIDGE_DIR': str(self.root / 'bridge'),
        }
        for event, expected in [('PreToolUse', {'decision': 'allow'}), ('Stop', {})]:
            proc = subprocess.run(command + [event], input=b'{broken', capture_output=True, env=env, timeout=5)
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(json.loads(proc.stdout), expected)
