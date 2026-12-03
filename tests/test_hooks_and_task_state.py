import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'scripts'))
from runner.plugin_config import load_config, read_object
from runner.task_state import Tasks
from runner.store import write_json


class HookStateTests(unittest.TestCase):
    def setUp(self):
        scratch = ROOT/'tests/.work'
        scratch.mkdir(exist_ok=True)
        self.directory = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.tasks = Tasks(self.root/'tasks')
        self.config = {**read_object(ROOT/'config/plugin.defaults.json')['continuousExecution'], 'enabled': True}
        self.payload = {'conversationId':'../中文会话','terminationReason':'NO_TOOL_CALL'}

    def activate(self, **fields):
        return self.tasks.command('set', self.payload['conversationId'], self.config,
                                  goal='Finish it', acceptance_criteria=['verified'], **fields)

    def test_explicit_state_and_stop_bounds(self):
        stop = lambda **extra: self.tasks.stop({**self.payload,**extra},self.config,self.root)
        self.assertEqual(stop(),{})
        self.activate(pending_items=['work'],max_continuations=2)
        self.assertEqual(stop(terminationReason='USER_CANCELED'),{})
        self.assertEqual(stop(terminationReason='model_stop'),{})
        self.assertEqual(stop(continuationActive=True),{})
        self.assertEqual(stop(executionNum=1)['decision'],'continue')
        self.assertEqual(stop(executionNum=1),{})
        self.assertEqual(stop(executionNum=2)['decision'],'continue')
        self.assertEqual(stop(executionNum=3),{})
        self.tasks.command('complete',self.payload['conversationId'],self.config)
        self.assertEqual(stop(),{})
        self.tasks.command('clear',self.payload['conversationId'],self.config)
        self.assertIsNone(self.tasks.command('get',self.payload['conversationId'],self.config))

    def test_failure_guard_and_known_run_completion(self):
        run = self.root/'runs'/'test-run'
        run.mkdir(parents=True)
        write_json(run/'result.json',{'status':'ok'})
        active = self.activate(pending_items=['work'],active_runs=[str(run)])
        for _ in range(3):
            self.tasks.post({**self.payload,'error':'same failure'},self.root)
        saved = self.tasks.command('get',self.payload['conversationId'],self.config)
        self.assertGreaterEqual(saved['lastUpdatedAt'],active['lastUpdatedAt'])
        self.assertEqual(saved['runStatuses'][str(run)],'ok')
        self.assertEqual(saved['consecutiveFailures'],3)
        self.assertEqual(self.tasks.stop(self.payload,self.config,self.root),{})
        self.tasks.post(self.payload,self.root)
        self.assertEqual(self.tasks.stop(self.payload,self.config,self.root)['decision'],'continue')

    def test_fresh_install_never_continues_a_preexisting_task_without_opt_in(self):
        self.activate(pending_items=['work'])
        path = self.root/'config.json'
        with patch.dict(os.environ, {'CODEX_SUBAGENT_PLUGIN_CONFIG':str(path)}):
            defaults, _ = load_config()
            self.assertFalse(defaults['continuousExecution']['enabled'])
            self.assertEqual(self.tasks.stop(self.payload, defaults['continuousExecution'], self.root), {})
            write_json(path, {'continuousExecution':{'enabled':True}})
            opted_in, _ = load_config()
            self.assertEqual(self.tasks.stop(self.payload, opted_in['continuousExecution'], self.root)['decision'], 'continue')

    def test_hook_stdin_bad_payload_fails_open(self):
        command = [sys.executable,'-B',str(ROOT/'scripts/plugin_hooks.py')]
        env = {**os.environ,'CODEX_SUBAGENT_TASK_STATE_DIR':str(self.root/'hook')}
        for event, expected in [('PreToolUse',{'decision':'allow'}),('Stop',{})]:
            proc = subprocess.run(command+[event],input=b'{broken',capture_output=True,env=env,timeout=5)
            self.assertEqual(proc.returncode,0)
            self.assertEqual(json.loads(proc.stdout),expected)
        self.assertFalse((self.root/'hook').exists())
