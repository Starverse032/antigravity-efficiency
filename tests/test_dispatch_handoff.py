import os, sys, tempfile, unittest, uuid
from pathlib import Path
from unittest.mock import patch
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'scripts'))
from mcp_server import Service, VERSIONS
from runner import cli
from runner.dispatch import reserve_task
from runner.store import initial_result, write_json

class HandoffTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.shared = self.root/'state'
        args = cli.parser().parse_args(['run'])
        args.workdir = str(self.root)
        args.state_dir = str(self.shared)
        args.task = 'Synthetic fixture'
        args.task_id = 'fixture-request'
        with patch.object(cli, 'resolve_runtime', return_value=sys.executable):
            self.req, self.prompt, self.schema = cli.prepare(args)
        self.run = Path(self.req['run_dir'])
        self.run.mkdir(parents=True)
        write_json(self.run/'request.json',self.req)
        res = initial_result(self.req)
        res.update(status='running',final_message='Never expose this',thread_id='private',progress={'secret':'Never expose this'})
        write_json(self.run/'result.json',res)
        write_json(self.run/'accepted.json',{'run_id':self.req['run_id'],'run_dir':str(self.run)})
        reserve_task(self.req,cli.fingerprint(self.req,self.prompt,self.schema))
        self.env = patch.dict(os.environ,{'CODEX_SUBAGENT_STATE_DIR':str(self.shared),'CODEX_SUBAGENT_PLUGIN_CONFIG':str(self.root/'absent.json')})
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_duplicate_receipt_does_not_probe_or_start(self):
        new = {**self.req, 'run_id':uuid.uuid4().hex, 'run_dir':str(self.shared/'runs'/'other')}
        with patch.object(cli,'probe_codex',side_effect=AssertionError('duplicate must not run a preflight subprocess')), patch.object(cli,'start',side_effect=AssertionError('duplicate must never launch')):
            self.assertEqual(cli.submit(new,self.prompt,self.schema), (self.run,True))
            with self.assertRaisesRegex(ValueError,'task ID conflict'):
                cli.submit(new,'different goal',self.schema)

    def test_read_only_receipt_exposes_only_fixed_metadata(self):
        wrapped=Service().call({'name':'codex_receipt','arguments':{'run_id':self.req['run_id']}},VERSIONS[-1])
        self.assertFalse(wrapped['isError'],wrapped)
        self.assertEqual(wrapped['structuredContent'],{'run_id':self.req['run_id'],'admission':'accepted','status':'running'})
        self.assertTrue(Service().call({'name':'codex_receipt','arguments':{'run_id':str(self.run)}},VERSIONS[-1])['isError'])
        self.assertTrue(Service().call({'name':'codex_receipt','arguments':{'run_id':uuid.uuid4().hex}},VERSIONS[-1])['isError'])

    def test_resume_never_launches_while_desktop_owns_or_has_unknown_lock(self):
        for lock in ('locked','unknown'):
            with self.subTest(lock=lock), patch('mcp_server.writer_lock_status', return_value=lock), patch.object(cli,'submit',side_effect=AssertionError('must not dispatch')):
                r=Service().call({'name':'codex_start','arguments':{'workdir':str(self.root),'task':'fixture','resume':str(uuid.uuid4())}},VERSIONS[-1])
                self.assertEqual(r['structuredContent']['code'],'thread_writer_busy')
                self.assertTrue(r['isError'])

    def test_worker_refuses_implicit_lane_resume_when_writer_busy(self):
        res = initial_result(self.req)
        write_json(self.run/'result.json',res)
        resume = str(uuid.uuid4())
        import time
        with patch.object(cli,'Ticket') as ticket, patch.object(cli,'writer_lock_status',return_value='locked'), patch.object(cli,'codex_home_dir',return_value=self.root/'private-codex'), patch.object(cli,'monitored_stage',side_effect=AssertionError('worker must not launch backend')):
            ticket.return_value.acquire.return_value={'thread':resume,'run_dir':'old run'}
            cli.supervise(self.run,{'request':dict(self.req),'queue_deadline':time.monotonic()+5})
        result=cli.read_result(self.run)
        self.assertEqual(result['status'],'thread_busy')
        self.assertEqual(result['thread_id'],resume)
        self.assertFalse((self.run/'backend-result.json').exists())

    @unittest.skipUnless(os.name == 'nt', 'requires Windows sharing semantics')
    def test_windows_exclusive_writer_is_detected_without_touching_its_lock(self):
        import ctypes as ct
        from ctypes import wintypes as w
        from runner.monitor import writer_lock_status
        tid=str(uuid.uuid4())
        native=self.root/'isolated-codex'
        folder=native/'thread-writer-locks'
        folder.mkdir(parents=True)
        lock_path=folder/f'{tid}.lock'
        lock_path.write_bytes(b'fixture lock')
        k=ct.WinDLL('kernel32', use_last_error=True)
        k.CreateFileW.argtypes=(w.LPCWSTR,w.DWORD,w.DWORD,w.LPVOID,w.DWORD,w.DWORD,w.HANDLE)
        k.CreateFileW.restype=w.HANDLE
        k.CloseHandle.argtypes=(w.HANDLE,)
        handle=k.CreateFileW(str(lock_path),0x80000000,0,None,3,0x80,None)
        self.assertNotEqual(handle,ct.c_void_p(-1).value,ct.get_last_error())
        try:
            self.assertEqual(writer_lock_status(native,tid),'locked')
            with patch('mcp_server.codex_home_dir',return_value=native),patch.object(cli,'submit',side_effect=AssertionError('must not start')):
                r=Service().call({'name':'codex_start','arguments':{'workdir':str(self.root),'task':'fixture','resume':tid}},VERSIONS[-1])
                self.assertEqual(r['structuredContent']['code'],'thread_writer_busy')
        finally:
            k.CloseHandle(handle)
        self.assertEqual(lock_path.read_bytes(),b'fixture lock')
        self.assertEqual(writer_lock_status(native,tid),'idle')
