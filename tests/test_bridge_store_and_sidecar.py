import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
sys.path.insert(0, str(ROOT / 'sidecars' / 'bridge'))

import bridge_sidecar  # noqa: E402
from mcp_server import Service, VERSIONS  # noqa: E402
from runner.bridge_store import (  # noqa: E402
    claim_next_job,
    enqueue_job,
    get_project,
    get_session,
    is_sidecar_alive,
    list_sessions,
    match_antigravity_project_id,
    normalize_workspace_key,
    upsert_project,
    upsert_session,
    wait_job,
    write_heartbeat,
)
import setup_bridge  # noqa: E402


class BridgeStoreAndSidecarTests(unittest.TestCase):
    def setUp(self):
        scratch = ROOT / 'tests/.work'
        scratch.mkdir(exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.bridge = self.root / 'bridge'

    def test_workspace_normalization_and_project_matching(self):
        repo = self.root / 'MyRepo'
        repo.mkdir()
        sub = repo / 'packages' / 'app'
        sub.mkdir(parents=True)
        self.assertEqual(normalize_workspace_key(repo), normalize_workspace_key(repo.as_uri()))

        gemini_cfg = self.root / 'gemini_config'
        (gemini_cfg / 'projects').mkdir(parents=True)
        (gemini_cfg / 'projects' / 'proj-123.json').write_text(
            json.dumps({
                'id': 'proj-123',
                'name': 'MyRepo',
                'projectResources': {'folders': [{'uri': repo.as_uri()}]},
            }),
            encoding='utf-8',
        )
        matched = match_antigravity_project_id(sub, gemini_cfg, explicit_dir=self.bridge)
        self.assertEqual(matched, 'proj-123')

        upsert_project(repo, antigravity_project_id='proj-123', codex_project_id='cx-1', explicit_dir=self.bridge)
        proj = get_project(repo, explicit_dir=self.bridge)
        self.assertEqual(proj['antigravity_project_id'], 'proj-123')
        self.assertEqual(proj['codex_project_id'], 'cx-1')

        upsert_session('codex', 't-1', parent_host='antigravity', parent_session_id='ag-1',
                       workdir=str(repo), status='ok', explicit_dir=self.bridge)
        rows = list_sessions(host='codex', workdir=repo, explicit_dir=self.bridge)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['parent_session_id'], 'ag-1')

    def test_sidecar_handles_create_get_list_and_send_jobs(self):
        seen_requests = []

        class _Resp:
            def __init__(self, payload: dict):
                self._raw = json.dumps(payload).encode('utf-8')

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self):
                return self._raw

        class _Opener:
            def open(self, req, timeout=None):
                body = json.loads(req.data.decode('utf-8'))
                headers = {k.lower(): v for k, v in req.header_items()}
                seen_requests.append((req.full_url, headers, body, timeout))
                if req.full_url.endswith('/CreateConversation'):
                    return _Resp({'conversation': {'id': 'ag-created-42', 'annotations': {'title': body.get('title', '')}}})
                if req.full_url.endswith('/GetConversation'):
                    return _Resp({'conversation': {'id': body['conversationId'], 'state': {'runState': 'RUN_STATE_IDLE'}}})
                if req.full_url.endswith('/ListConversations'):
                    return _Resp({'conversations': [{'id': 'ag-created-42'}]})
                if req.full_url.endswith('/UpdateConversation'):
                    return _Resp({'conversation': {'id': body['conversationId'], 'annotations': body.get('annotations', {})}})
                raise AssertionError(f'Unexpected URL: {req.full_url}')

        repo = self.root / 'repo'
        repo.mkdir()
        fake_agentapi = self.root / ('agentapi.cmd' if os.name == 'nt' else 'agentapi')
        if os.name == 'nt':
            fake_agentapi.write_text('@echo off\necho sent-ok %*\n', encoding='utf-8')
        else:
            fake_agentapi.write_text('#!/bin/sh\necho "sent-ok $*"\n', encoding='utf-8')
            fake_agentapi.chmod(0o755)

        env = {
            'ANTIGRAVITY_LS_ADDRESS': '127.0.0.1:54321',
            'ANTIGRAVITY_CSRF_TOKEN': 'secret-csrf-token',
            'AGENT_BRIDGE_DIR': str(self.bridge),
        }
        with (
            patch.dict(os.environ, env),
            patch.object(bridge_sidecar.urllib.request, 'build_opener', return_value=_Opener()),
            patch.object(bridge_sidecar, 'find_agentapi', return_value=str(fake_agentapi)),
        ):
            write_heartbeat('antigravity-desktop-sidecar', {'conversation_service': True}, explicit_dir=self.bridge)
            self.assertTrue(is_sidecar_alive(explicit_dir=self.bridge))

            job_create = enqueue_job('antigravity', 'create_conversation', {
                'prompt': 'Check auth module',
                'workdir': str(repo),
                'parent_host': 'codex',
                'parent_session_id': 'codex-thread-9',
                'title': 'Auth check',
            }, explicit_dir=self.bridge)
            self.assertTrue(bridge_sidecar.process_one_job(str(self.bridge)))
            done = wait_job(job_create, timeout_s=2.0, explicit_dir=self.bridge)
            self.assertEqual(done['status'], 'completed')
            self.assertEqual(done['result']['conversation_id'], 'ag-created-42')
            self.assertFalse(done['result']['desktop_synced'])

            job_create_sync = enqueue_job('antigravity', 'create_conversation', {
                'prompt': 'Visible task',
                'workdir': str(repo),
                'sync_desktop': True,
            }, explicit_dir=self.bridge)
            self.assertTrue(bridge_sidecar.process_one_job(str(self.bridge)))
            done_sync = wait_job(job_create_sync, timeout_s=2.0, explicit_dir=self.bridge)
            self.assertTrue(done_sync['result']['desktop_synced'])

            job_toggle = enqueue_job('antigravity', 'set_desktop_sync', {
                'conversation_id': 'ag-created-42',
                'synced': True,
            }, explicit_dir=self.bridge)
            self.assertTrue(bridge_sidecar.process_one_job(str(self.bridge)))
            done_toggle = wait_job(job_toggle, timeout_s=2.0, explicit_dir=self.bridge)
            self.assertTrue(done_toggle['result']['desktop_synced'])
            self.assertFalse(done_toggle['result']['archived'])

            sess = get_session('antigravity', 'ag-created-42', explicit_dir=self.bridge)
            self.assertIsNotNone(sess)
            self.assertEqual(sess['parent_session_id'], 'codex-thread-9')

            job_get = enqueue_job('antigravity', 'get_conversation', {'conversation_id': 'ag-created-42'}, explicit_dir=self.bridge)
            self.assertTrue(bridge_sidecar.process_one_job(str(self.bridge)))
            done_get = wait_job(job_get, timeout_s=2.0, explicit_dir=self.bridge)
            self.assertEqual(done_get['result']['conversation']['state']['runState'], 'RUN_STATE_IDLE')

            job_send = enqueue_job('antigravity', 'send_message', {
                'conversation_id': 'ag-created-42',
                'prompt': 'Follow up now',
                'title': 'Must Not Be Sent',
            }, explicit_dir=self.bridge)
            self.assertTrue(bridge_sidecar.process_one_job(str(self.bridge)))
            done_send = wait_job(job_send, timeout_s=2.0, explicit_dir=self.bridge)
            self.assertTrue(done_send['result']['sent'])
            self.assertIn('sent-ok', done_send['result']['output'])
            self.assertIn('--as-user', done_send['result']['output'])
            self.assertNotIn('--title', done_send['result']['output'])

        self.assertEqual(seen_requests[0][0], 'http://127.0.0.1:54321/product.v1.ConversationService/CreateConversation')
        self.assertEqual(seen_requests[0][2]['prompt'], [{'text': 'Check auth module'}])
        self.assertEqual(seen_requests[0][1].get('x-antigravity-csrf-token'), 'secret-csrf-token')
        self.assertEqual(seen_requests[0][1].get('connect-protocol-version'), '1')
        self.assertEqual(seen_requests[1][0], 'http://127.0.0.1:54321/product.v1.ConversationService/UpdateConversation')
        self.assertEqual(seen_requests[1][2]['annotations'], {'archived': True})
        self.assertEqual(seen_requests[2][0], 'http://127.0.0.1:54321/product.v1.ConversationService/CreateConversation')
        self.assertEqual(seen_requests[3][0], 'http://127.0.0.1:54321/product.v1.ConversationService/UpdateConversation')
        self.assertEqual(seen_requests[3][2]['annotations'], {'archived': False})

    def test_bridge_job_coalescing_and_control_priority(self):
        p1 = enqueue_job('antigravity', 'get_conversation', {'conversation_id': 'cid-1'}, explicit_dir=self.bridge)
        p2 = enqueue_job('antigravity', 'get_conversation', {'conversation_id': 'cid-1'}, explicit_dir=self.bridge)
        self.assertEqual(p1, p2)
        c1 = enqueue_job('antigravity', 'create_conversation', {'prompt': 'hi'}, explicit_dir=self.bridge)
        first = claim_next_job('antigravity', explicit_dir=self.bridge)
        self.assertIsNotNone(first)
        self.assertEqual(first['job_id'], c1)
        second = claim_next_job('antigravity', explicit_dir=self.bridge)
        self.assertIsNotNone(second)
        self.assertEqual(second['job_id'], p1)
        self.assertIsNone(claim_next_job('antigravity', explicit_dir=self.bridge))

    def test_setup_bridge_enable_disable(self):
        cfg_file = self.root / 'config.json'
        cfg_file.write_text(json.dumps({'sidecars': {'other/sidecar': {'enabled': True}}}), encoding='utf-8')
        self.assertEqual(setup_bridge.main(['--enable', '--config-path', str(cfg_file)]), 0)
        saved = json.loads(cfg_file.read_text(encoding='utf-8'))
        self.assertTrue(saved['sidecars']['antigravity-efficiency/bridge']['enabled'])
        self.assertTrue(saved['sidecars']['other/sidecar']['enabled'])
        self.assertEqual(setup_bridge.main(['--disable', '--config-path', str(cfg_file)]), 0)
        saved2 = json.loads(cfg_file.read_text(encoding='utf-8'))
        self.assertFalse(saved2['sidecars']['antigravity-efficiency/bridge']['enabled'])

    def test_codex_read_session_and_list_threads_with_desktop(self):
        codex_home = self.root / '.codex'
        sess_dir = codex_home / 'sessions' / '2026' / '12' / '17'
        sess_dir.mkdir(parents=True)
        tid = '01a2077a-0332-79b1-bf3c-1b0011013f44'
        repo = self.root / 'repo'
        repo.mkdir()
        rollout = sess_dir / f'rollout-2026-12-17T10-00-00-{tid}.jsonl'
        rollout.write_text('\n'.join([
            json.dumps({'timestamp': '2026-12-17T10:00:00Z', 'type': 'event_msg', 'payload': {'type': 'task_started', 'turn_id': 'turn-1'}}),
            json.dumps({'timestamp': '2026-12-17T10:00:01Z', 'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': 'Inspect README'}]}}),
            json.dumps({'timestamp': '2026-12-17T10:00:05Z', 'type': 'event_msg', 'payload': {'type': 'task_complete', 'turn_id': 'turn-1', 'last_agent_message': 'Done checking README.'}}),
        ]) + '\n', encoding='utf-8')
        db = codex_home / 'state_5.sqlite'
        conn = sqlite3.connect(db)
        conn.executescript('''
            CREATE TABLE projects (id TEXT PRIMARY KEY, name TEXT NOT NULL);
            CREATE TABLE threads (
                id TEXT PRIMARY KEY, rollout_path TEXT NOT NULL, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
                created_at_ms INTEGER, updated_at_ms INTEGER, cwd TEXT NOT NULL, title TEXT NOT NULL,
                name TEXT, model TEXT, reasoning_effort TEXT, tokens_used INTEGER DEFAULT 0,
                project_id TEXT, git_branch TEXT, sandbox_policy TEXT DEFAULT '{"type":"workspace-write"}'
            );
        ''')
        conn.execute(
            "INSERT INTO threads VALUES (?, ?, 1000, 2000, 1000000, 2000000, ?, 'Inspect README', 'README Check', 'gpt-6', 'high', 500, 'p1', 'main', '{\"type\":\"workspace-write\"}')",
            (tid, str(rollout), str(repo)),
        )
        conn.commit()
        conn.close()

        env = {
            'CODEX_HOME': str(codex_home),
            'CODEX_SUBAGENT_STATE_DIR': str(self.root / 'state'),
            'CODEX_SUBAGENT_PLUGIN_CONFIG': str(self.root / 'absent.json'),
            'AGENT_BRIDGE_DIR': str(self.bridge),
        }
        with patch.dict(os.environ, env):
            srv = Service()
            listed = srv.call({'name': 'codex_list_threads', 'arguments': {'workdir': str(repo), 'include_desktop': True}}, VERSIONS[-1])
            threads = listed['structuredContent']['threads']
            self.assertEqual(len(threads), 1)
            self.assertEqual(threads[0]['thread_id'], tid)
            self.assertEqual(threads[0]['source'], 'codex-desktop')

            session = srv.call({'name': 'codex_read_session', 'arguments': {'thread_id': tid, 'workdir': str(repo)}}, VERSIONS[-1])
            data = session['structuredContent']
            self.assertFalse(session['isError'])
            self.assertEqual(data['thread_id'], tid)
            self.assertEqual(data['turns'][0]['user_prompt'], 'Inspect README')
            self.assertEqual(data['turns'][0]['assistant_reply'], 'Done checking README.')
