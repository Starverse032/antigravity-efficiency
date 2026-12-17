import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'scripts'))
from mcp_server import Service, VERSIONS
from runner.plugin_config import redact


class MCPTests(unittest.TestCase):
    def test_all_supported_protocols_and_tool_list(self):
        events = [{'jsonrpc':'2.0','id':index,'method':'initialize','params':{'protocolVersion':v}}
                  for index,v in enumerate(VERSIONS)]
        events += [{'jsonrpc':'2.0','method':'notifications/initialized'},
                   {'jsonrpc':'2.0','id':10,'method':'ping'},
                   {'jsonrpc':'2.0','id':11,'method':'tools/list'},
                   {'jsonrpc':'2.0','id':12,'method':'resources/list'}]
        payload = ''.join(json.dumps(event)+'\n' for event in events).encode()
        result = subprocess.run([sys.executable,'-B',str(ROOT/'scripts/mcp_server.py')],
                                input=payload,capture_output=True,timeout=10)
        self.assertEqual(result.returncode,0,result.stderr)
        rows = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual([row['result']['protocolVersion'] for row in rows[:4]],list(VERSIONS))
        self.assertEqual(rows[4]['result'],{})
        self.assertEqual(len(rows[5]['result']['tools']),13)
        self.assertEqual(rows[6]['result']['resources'][0]['mimeType'],'text/html;profile=mcp-app')

    def test_config_merge_redaction_and_path_precedence(self):
        scratch = ROOT/'tests/.work'
        scratch.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=scratch) as name:
            path = Path(name)/'custom.json'
            local = Path(name)/'data'
            local.mkdir()
            (local/'config.json').write_text('{"codex":{"defaultBackend":"sdk"}}')
            path.write_text('{"codex":{"maxParallelLanes":2}}')
            with patch.dict(os.environ,{'CODEX_SUBAGENT_PLUGIN_CONFIG':str(path),'PLUGIN_DATA':str(local)}):
                server = Service()
                result = server.call({'name':'codex_config'}, VERSIONS[-1])
                config = result['structuredContent']
                self.assertEqual(config['config_path'],str(path))
                self.assertEqual(config['config']['codex']['maxParallelLanes'],2)
                self.assertEqual(config['config']['codex']['defaultBackend'],'app_server')
                self.assertNotIn('structuredContent',server.call({'name':'codex_config'}, VERSIONS[0]))
        self.assertEqual(redact('token=sample-cred'), '[已脱敏]')
        self.assertNotIn('ghp_123456789123456789',redact({'message':'ghp_123456789123456789'})['message'])

    def test_real_runner_reused_for_inline_task_and_async_receipt(self):
        scratch = ROOT/'tests/.work'
        scratch.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=scratch) as name:
            base = Path(name)
            shutil.copyfile(ROOT/'tests/fixtures/exec',base/'exec')
            env = {'CODEX_SUBAGENT_STATE_DIR':str(base/'state'),
                   'CODEX_SUBAGENT_PLUGIN_CONFIG':str(base/'absent.json'),
                   'CODEX_SUBAGENT_CODEX':sys.executable}
            spec = {'workdir':str(base),'task':'请验证 UTF-8','task_id':'request','backend':'cli',
                    'checks':[[sys.executable,'-c','raise SystemExit(0)']]}
            with patch.dict(os.environ,env):
                server = Service()
                start = server.call({'name':'codex_start','arguments':spec},VERSIONS[-1])
                self.assertFalse(start['isError'],start)
                run = Path(start['structuredContent']['run_dir'])
                result = server.tool('codex_wait',{'run_dir':str(run),'timeout':12})
                self.assertEqual(result['status'],'ok',result)
                self.assertEqual(result['verification']['checks'][0]['status'],'passed')
                self.assertEqual((run/'prompt.md').read_text('utf-8'),spec['task'])
                same = server.tool('codex_run',spec)
                self.assertEqual(result['run_id'],same['run_id'])
                self.assertEqual(server.tool('codex_status',{'run_dir':str(run)})['status'],'ok')
                self.assertEqual(server.tool('codex_cancel',{'run_dir':str(run)})['status'],'ok')

    def test_doctor_cache(self):
        server = Service()
        with patch('doctor.diagnose',return_value={'ok':True}) as diagnose:
            server.tool('codex_doctor',{})
            server.tool('codex_doctor',{})
            self.assertEqual(diagnose.call_count,1)
            server.tool('codex_doctor',{'refresh':True})
            self.assertEqual(diagnose.call_count,2)

    def test_stdio_tool_call_and_unknown_fields(self):
        scratch = ROOT/'tests/.work'
        scratch.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=scratch) as name:
            env = {**os.environ,'PLUGIN_DATA':name,
                   'CODEX_SUBAGENT_PLUGIN_CONFIG':str(Path(name)/'absent.json')}
            calls = [
                {'jsonrpc':'2.0','id':1,'method':'initialize',
                 'params':{'protocolVersion':VERSIONS[-1]}},
                {'jsonrpc':'2.0','id':2,'method':'tools/call','params':{'name':'codex_config'}},
                {'jsonrpc':'2.0','id':3,'method':'tools/call','params':{
                    'name':'codex_config','arguments':{'write':True}}},
            ]
            result = subprocess.run([sys.executable,'-B',str(ROOT/'scripts/mcp_server.py')],
                                    input=''.join(json.dumps(c)+'\n' for c in calls).encode(),
                                    env=env,capture_output=True,timeout=10)
            self.assertEqual(result.returncode,0,result.stderr)
            rows = {row['id']:row for row in map(json.loads,result.stdout.splitlines())}
            self.assertEqual(rows[2]['result']['structuredContent']['config']['codex']['defaultBackend'],'app_server')
            self.assertTrue(rows[3]['result']['isError'])
