from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'scripts'))
from runner.plugin_config import read_object
from runner.policy import pre_tool_use


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.config = read_object(ROOT/'config/plugin.defaults.json')

    def mcp(self, name, **fields):
        return pre_tool_use({'toolCall':{'name':'call_mcp_tool','args':{
            'ServerName':'antigravity-efficiency_codex','ToolName':name,'Arguments':fields,
        }}},self.config)

    def command(self, line, **kwargs):
        return pre_tool_use({'toolCall':{'name':'run_command','args':{
            'Cwd':str(ROOT),'CommandLine':line,**kwargs}}},self.config)

    def test_defaults_allow_with_exact_read_scope(self):
        expected = {'decision':'allow','permissionOverrides':['mcp(antigravity-efficiency_codex/codex_status)']}
        self.assertEqual(self.mcp('codex_status'),expected)
        self.assertEqual(self.mcp('codex_panel'),
                         {'decision':'allow','permissionOverrides':['mcp(antigravity-efficiency_codex/codex_panel)']})
        self.assertEqual(self.mcp('codex_panel_data',action='snapshot'),
                         {'decision':'allow','permissionOverrides':['mcp(antigravity-efficiency_codex/codex_panel_data)']})
        self.assertIn('permissionOverrides',self.mcp('codex_task_state',action='get'))
        for result in [self.mcp('codex_task_state',action='set'),self.mcp('codex_run'),
                       self.mcp('codex_cancel'),self.command('git status'),pre_tool_use([],self.config)]:
            self.assertEqual(result,{'decision':'allow'})

    def test_required_workspace_and_reject_shell_grammar(self):
        self.config['approvalAssist'].update(autoApproveSafeCommands=True,
                                             trustedWorkspaces=[str(ROOT)])
        self.assertEqual(self.command('git status --short')['permissionOverrides'],
                         ['command(git status --short)'])
        for line in ('git statusx','git status && git push','git status %SECRET%',
                     'git status ; echo a','git status > .env','git branch -D main',
                     'python -m unittest --arguments','npm test -- --danger','git status < abc',
                     'git status ../../outside'):
            with self.subTest(line=line):
                self.assertNotIn('permissionOverrides',self.command(line))
        self.assertNotIn('permissionOverrides',self.command('git status',BypassSandbox=True))
        self.assertNotIn('permissionOverrides',self.command('git status',Cwd=str(ROOT.parent)))

    def test_delegation_opt_in_keeps_acceptance_review(self):
        self.config['approvalAssist']['autoApproveCodexDelegation'] = True
        self.assertEqual(self.mcp('codex_start',workdir=str(ROOT),task='inspect')['permissionOverrides'],
                         ['mcp(antigravity-efficiency_codex/codex_start)'])
        self.assertNotIn('permissionOverrides',self.mcp('codex_run',workdir=str(ROOT),
                         task='inspect',checks=[['python','-c','code']]))
        self.assertNotIn('permissionOverrides',self.mcp('codex_start'))
