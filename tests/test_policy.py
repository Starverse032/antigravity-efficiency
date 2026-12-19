from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
from runner.plugin_config import read_object
from runner.policy import pre_tool_use


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.config = read_object(ROOT / 'config/plugin.defaults.json')

    def mcp(self, name, **fields):
        return pre_tool_use({'toolCall': {'name': 'call_mcp_tool', 'args': {
            'ServerName': 'antigravity-efficiency_codex', 'ToolName': name, 'Arguments': fields,
        }}}, self.config)

    def command(self, line, **kwargs):
        return pre_tool_use({'toolCall': {'name': 'run_command', 'args': {
            'Cwd': str(ROOT), 'CommandLine': line, **kwargs}}}, self.config)

    def test_defaults_auto_approve_only_readonly_plugin_tools_without_reason(self):
        for tool_name in ('codex_status', 'codex_wait', 'codex_receipt', 'codex_list_threads',
                          'codex_read_session', 'codex_doctor', 'codex_config',
                          'codex_panel', 'codex_panel_data'):
            res = self.mcp(tool_name)
            self.assertEqual(res, {
                'decision': 'auto_approve',
                'permissionOverrides': [f'mcp(antigravity-efficiency_codex/{tool_name})'],
            })
            self.assertNotIn('reason', res)

        for result in [self.mcp('codex_run', workdir=str(ROOT), task='x'),
                       self.mcp('codex_start', workdir=str(ROOT), task='x'),
                       self.mcp('codex_cancel', run_dir='x'),
                       self.mcp('codex_panel_send', prompt='x', run_dir='r', thread_id='t'),
                       self.command('git status'),
                       pre_tool_use([], self.config)]:
            self.assertEqual(result, {'decision': 'allow'})

    def test_disabled_approval_assist_falls_back_to_allow(self):
        self.config['approvalAssist']['enabled'] = False
        self.assertEqual(self.mcp('codex_status'), {'decision': 'allow'})

    def test_delegated_workdir_auto_approves_only_inside_workdir(self):
        repo = ROOT / 'tests' / '.work' / 'policy_repo'
        sibling = ROOT / 'tests' / '.work' / 'policy_repo2'
        inside_file = repo / 'lab.py'
        outside_file = sibling / 'secret.py'

        res_in = pre_tool_use(
            {'toolCall': {'name': 'edit_file', 'args': {'Path': str(inside_file)}}},
            self.config,
            delegated_workdir=str(repo),
        )
        self.assertEqual(res_in['decision'], 'auto_approve')
        self.assertEqual(
            res_in['permissionOverrides'],
            [f'write_file({inside_file.resolve()})', f'edit_file({inside_file.resolve()})'],
        )

        res_out = pre_tool_use(
            {'toolCall': {'name': 'edit_file', 'args': {'Path': str(outside_file)}}},
            self.config,
            delegated_workdir=str(repo),
        )
        self.assertEqual(res_out, {'decision': 'allow'})

        res_normal = pre_tool_use(
            {'toolCall': {'name': 'edit_file', 'args': {'Path': str(inside_file)}}},
            self.config,
        )
        self.assertEqual(res_normal, {'decision': 'allow'})
