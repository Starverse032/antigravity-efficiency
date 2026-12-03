import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
from plugin_hooks import handle
from runner.monitor import collect_monitor_snapshot
from runner.push_note import explain_push


class PushNoteTests(unittest.TestCase):
    def test_push_intent_not_success_and_scoped_target(self):
        plain = explain_push('git push -u origin HEAD:refs/heads/main')
        self.assertIn('origin', plain['text'])
        self.assertIn('main', plain['text'])
        self.assertIn('上游', plain['text'])
        self.assertIn('未核实', plain['text'])
        dry = explain_push('git push --dry-run origin :refs/heads/main')
        self.assertIn('预演', dry['title'])
        self.assertIn('删除', dry['text'])
        self.assertIn('不会提交', dry['text'])
        self.assertIn('覆盖', explain_push('git push --force-with-lease origin main')['text'])
        self.assertIn('多个', explain_push('git push --mirror origin')['text'])

    def test_unknown_does_not_repeat_operands_or_guess(self):
        for value in ['git push https://member:FAKE_PRIVATE@invalid.test/x main',
                      'git push origin main && echo FAKE_PRIVATE',
                      'git push --receive-pack=FAKE_PRIVATE origin main',
                      'git push origin main\necho FAKE_PRIVATE',
                      'git push -n origin main --no-dry-run',
                      'git push origin FAKE_PRIVATE:refs/custom/FAKE_PRIVATE']:
            note = explain_push(value)
            self.assertEqual(note['title'], '推送命令需要人工核对')
            self.assertNotIn('FAKE_PRIVATE', str(note))
        self.assertIsNone(explain_push('echo git push origin main'))

    def test_hook_card_is_not_an_approval_and_cannot_cross_scopes(self):
        with TemporaryDirectory() as tmp, patch.dict('os.environ', {'CODEX_SUBAGENT_STATE_DIR':tmp}):
            root = Path(tmp)
            def event(cid, cmd, key='call-one'):
                return {'conversationId':cid, 'cwd':tmp, 'toolCall':{'name':'run_command','id':key,
                        'args':{'CommandLine':cmd}}}
            def snap(cid, **kw):
                with patch('runner.monitor.codex_home_dir', return_value=root / 'empty-codex'):
                    return collect_monitor_snapshot(root, conversation_id=cid, **kw)
            with patch('plugin_hooks.state_dir', return_value=root):
                reply = handle('PreToolUse', event('ag-1', 'git push --dry-run origin release-FAKE_PRIVATE'))
                self.assertEqual(set(reply), {'decision','reason'})
                self.assertEqual(reply['decision'], 'allow')
                self.assertNotIn('FAKE_PRIVATE', reply['reason'])
                first = snap('ag-1')
                self.assertEqual(first['push_note']['title'], '预演 Git 推送')
                self.assertEqual(first['review']['binding'], 'unbound') # cannot grant a Codex binding
                handle('PreToolUse', event('ag-1', 'git push --dry-run origin release-FAKE_PRIVATE'))
                self.assertEqual(snap('ag-1')['push_note'], first['push_note'])  # same call, no new prompt/card
                self.assertNotIn('push_note', snap('ag-2'))
                self.assertNotIn('push_note', snap('ag-1', scope='all'))
                self.assertNotIn('push_note', snap('ag-1', workdir=str(root/'elsewhere')))
                self.assertNotIn('push_note', snap(''))
                with patch('runner.monitor.time.time', return_value=first['push_note']['observed_at']+650):
                    self.assertNotIn('push_note', snap('ag-1'))
                handle('PreToolUse', event('ag-1','git push --delete origin main',key=''))
                self.assertEqual(snap('ag-1')['push_note'], first['push_note'])
            raw = (root / 'monitor-links.sqlite3').read_bytes()
            self.assertNotIn(b'FAKE_PRIVATE', raw)
            self.assertNotIn(b'call-one', raw)


if __name__ == '__main__':
    unittest.main()
