from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
from mcp_server import PANEL_URI, Service, VERSIONS
from plugin_hooks import handle as hook_handle
from runner.monitor import (
    collect_monitor_snapshot,
    extract_single_line_title,
    link_submitted_run,
    list_desktop_threads_for_workdir,
    read_session_detail,
    record_hook_pre_tool_use,
    render_monitor_html,
)
from runner.processes import process_birth
from runner.store import read_json, write_json


def build_fake_codex_home(base: Path) -> tuple[Path, str, str]:
    codex_home = base / '.codex'
    sess_dir = codex_home / 'sessions' / '2026' / '12' / '01'
    sess_dir.mkdir(parents=True)
    (codex_home / 'thread-writer-locks').mkdir(parents=True)

    sub_thread = '01a2077a-0332-79b1-bf3c-1b0011013f33'
    unrelated_desktop_thread = '01a1ef42-dec3-7872-b1ea-1a33103932ba'
    now_dt = datetime.now(timezone.utc)
    now = int(now_dt.timestamp())
    iso = lambda offset: (now_dt + timedelta(seconds=offset)).strftime('%Y-%m-%dT%H:%M:%SZ')

    rollout = sess_dir / f'rollout-2026-12-01T11-00-00-{sub_thread}.jsonl'
    rollout.write_text('\n'.join([
        json.dumps({'timestamp': iso(-30), 'type': 'event_msg', 'payload': {'type': 'task_started'}}),
        json.dumps({'timestamp': iso(-25), 'type': 'response_item', 'payload': {'type': 'custom_tool_call', 'call_id': 'c1', 'name': 'exec', 'input': 'pytest tests/'}}),
        json.dumps({'timestamp': iso(-20), 'type': 'response_item', 'payload': {'type': 'custom_tool_call_output', 'call_id': 'c1', 'output': '79 passed'}}),
        json.dumps({'timestamp': iso(-10), 'type': 'event_msg', 'payload': {'type': 'agent_message', 'message': '正在执行修复'}}),
    ]) + '\n', encoding='utf-8')

    db = codex_home / 'state_5.sqlite'
    conn = sqlite3.connect(db)
    conn.executescript('''
        CREATE TABLE projects (id TEXT PRIMARY KEY, name TEXT NOT NULL, metadata TEXT NOT NULL DEFAULT '{}', position INTEGER NOT NULL, created_at_ms INTEGER NOT NULL, updated_at_ms INTEGER NOT NULL);
        CREATE TABLE project_roots (project_id TEXT NOT NULL, position INTEGER NOT NULL, path TEXT NOT NULL, PRIMARY KEY (project_id, position));
        CREATE TABLE thread_spawn_edges (parent_thread_id TEXT NOT NULL, child_thread_id TEXT NOT NULL PRIMARY KEY, status TEXT NOT NULL);
        CREATE TABLE threads (
            id TEXT PRIMARY KEY, rollout_path TEXT NOT NULL, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
            source TEXT NOT NULL, model_provider TEXT NOT NULL, cwd TEXT NOT NULL, title TEXT NOT NULL,
            sandbox_policy TEXT NOT NULL, approval_mode TEXT NOT NULL, tokens_used INTEGER NOT NULL DEFAULT 0,
            has_user_event INTEGER NOT NULL DEFAULT 0, archived INTEGER NOT NULL DEFAULT 0, archived_at INTEGER,
            git_sha TEXT, git_branch TEXT, git_origin_url TEXT, cli_version TEXT NOT NULL DEFAULT '',
            first_user_message TEXT NOT NULL DEFAULT '', agent_nickname TEXT, agent_role TEXT,
            memory_mode TEXT NOT NULL DEFAULT 'enabled', model TEXT, reasoning_effort TEXT, agent_path TEXT,
            created_at_ms INTEGER, updated_at_ms INTEGER, thread_source TEXT, preview TEXT NOT NULL DEFAULT '',
            recency_at INTEGER NOT NULL DEFAULT 0, recency_at_ms INTEGER NOT NULL DEFAULT 0,
            history_mode TEXT NOT NULL DEFAULT 'legacy', name TEXT, is_pinned INTEGER NOT NULL DEFAULT 0,
            thread_section_id TEXT, section_position INTEGER, section_entered_at_ms INTEGER,
            project_id TEXT, originator TEXT
        );
    ''')
    workspace = str(base / 'repo')
    (base / 'repo').mkdir(exist_ok=True)
    conn.execute("INSERT INTO projects VALUES ('proj-1', '椰椰杯', '{}', 0, 1000, 2000)")
    conn.execute(
        '''INSERT INTO threads (id, rollout_path, created_at, updated_at, source, model_provider, cwd, title,
           sandbox_policy, approval_mode, tokens_used, archived, first_user_message, model, reasoning_effort,
           thread_source, name, project_id, originator) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
        (sub_thread, '\\\\?\\' + str(rollout), now - 60, now, 'exec', 'openai', '\\\\?\\' + workspace,
         '修复鉴权', '{"type":"workspace-write"}', 'never', 12000, 0, '修复鉴权', 'gpt-6.2-sol', 'high',
         'user', '鉴权修复子任务', 'proj-1', 'codex_exec'),
    )
    conn.execute(
        '''INSERT INTO threads (id, rollout_path, created_at, updated_at, source, model_provider, cwd, title,
           sandbox_policy, approval_mode, tokens_used, archived, first_user_message, model, reasoning_effort,
           thread_source, name, project_id, originator) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
        (unrelated_desktop_thread, '', now - 10, now - 2, 'vscode', 'openai', 'C:\\Users\\Other',
         '无关桌面端普通对话', '{"type":"managed"}', 'on-request', 99000, 0, '无关桌面端普通对话', 'gpt-6.2-sol', 'medium',
         'user', '无关桌面端普通对话', None, 'Codex Desktop'),
    )
    conn.commit()
    conn.close()
    return codex_home, sub_thread, unrelated_desktop_thread


class MonitorAndMcpAppTests(unittest.TestCase):
    def setUp(self):
        scratch = ROOT / 'tests/.work'
        scratch.mkdir(exist_ok=True)
        self.tempdir = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(self.tempdir.cleanup)
        self.base = Path(self.tempdir.name)
        self.codex_home, self.sub_thread, self.unrelated_thread = build_fake_codex_home(self.base)
        self.state_dir = self.base / 'state'

        self.run_conv_a = self.state_dir / 'runs' / '20261201T030000Z-aaaa12345678'
        self.run_conv_b = self.state_dir / 'runs' / '20261201T030100Z-bbbb12345678'
        self.run_live = self.state_dir / 'runs' / '20261201T030200Z-cccc12345678'
        self.run_conv_a.mkdir(parents=True)
        self.run_conv_b.mkdir(parents=True)
        self.run_live.mkdir(parents=True)

        # Turn 1 (completed) in conv-a -> reasoning MUST be hidden
        write_json(self.run_conv_a / 'request.json', {
            'run_id': 'aaaa12345678aaaa12345678aaaa1234',
            'run_dir': str(self.run_conv_a),
            'workdir': str(self.base / 'repo'),
            'lane': 'auth',
            'backend': 'cli',
            'model': 'gpt-6.2-sol',
            'effort': 'high',
            'sandbox': 'workspace-write',
            'ephemeral': False,
            'created_at': time.time() - 120,
        })
        write_json(self.run_conv_a / 'result.json', {
            'run_id': 'aaaa12345678aaaa12345678aaaa1234',
            'run_dir': str(self.run_conv_a),
            'status': 'ok',
            'thread_id': self.sub_thread,
            'duration_s': 8.5,
            'final_message': '第一轮已完成修复 token=Bearer supersecrettoken',
            'changed_files': ['src/auth.py'],
            'verification': {'status': 'passed', 'checks': [{'index': 1, 'status': 'passed', 'exit_code': 0}]},
        })
        (self.run_conv_a / 'prompt.md').write_text(
            '# Task\n排查并修复鉴权竞态问题 token=sk-secret1234567890\n\nPut exported deliverables inside this run-owned directory: /tmp/x',
            encoding='utf-8',
        )
        (self.run_conv_a / 'events.jsonl').write_text('\n'.join([
            json.dumps({'type': 'thread.started', 'thread_id': self.sub_thread}),
            json.dumps({'type': 'item.completed', 'item': {'id': 'r1', 'type': 'reasoning', 'text': '已完成推理不应展示'}}),
            json.dumps({'type': 'item.completed', 'item': {'id': 'cmd1', 'type': 'command_execution', 'command': 'pytest tests/auth', 'exit_code': 0, 'aggregated_output': 'ok'}}),
            json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 100}}),
        ]) + '\n', encoding='utf-8')

        # Separate subagent run in conv-b
        write_json(self.run_conv_b / 'request.json', {
            'run_id': 'bbbb12345678bbbb12345678bbbb1234',
            'run_dir': str(self.run_conv_b),
            'workdir': str(self.base / 'repo'),
            'lane': 'docs',
            'created_at': time.time() - 60,
        })
        write_json(self.run_conv_b / 'result.json', {
            'run_id': 'bbbb12345678bbbb12345678bbbb1234',
            'run_dir': str(self.run_conv_b),
            'status': 'ok',
            'thread_id': '01a227ce-5d5c-7780-9cef-cccccccccccc',
            'duration_s': 4.0,
            'final_message': '文档已更新',
        })
        (self.run_conv_b / 'prompt.md').write_text('更新 README 文档', encoding='utf-8')

        # Active live running subagent in conv-a (second turn on same sub_thread)
        write_json(self.run_live / 'request.json', {
            'run_id': 'cccc12345678cccc12345678cccc1234',
            'run_dir': str(self.run_live),
            'workdir': str(self.base / 'repo'),
            'lane': 'auth',
            'created_at': time.time() - 5,
        })
        write_json(self.run_live / 'result.json', {
            'run_id': 'cccc12345678cccc12345678cccc1234',
            'run_dir': str(self.run_live),
            'status': 'running',
            'thread_id': self.sub_thread,
            'worker_pid': os.getpid(),
            'worker_birth': process_birth(os.getpid()),
        })
        (self.run_live / 'prompt.md').write_text('补充边界测试并复核', encoding='utf-8')
        (self.run_live / 'events.jsonl').write_text('\n'.join([
            json.dumps({'type': 'turn.started'}),
            json.dumps({'type': 'item.completed', 'item': {'id': 'r_live', 'type': 'reasoning', 'text': '正在检查锁边界'}}),
            json.dumps({'type': 'item.started', 'item': {'id': 'cmd_live', 'type': 'command_execution', 'command': 'python -m unittest'}}),
        ]) + '\n', encoding='utf-8')

        for run, owner in ((self.run_conv_a, 'conv-A'), (self.run_live, 'conv-A'), (self.run_conv_b, 'conv-B')):
            link_submitted_run(self.state_dir, read_json(run / 'request.json'), '', explicit_conversation_id=owner)

    def panel_call(self, fields, tool='codex_panel_data'):
        with patch.dict(os.environ, {
            'CODEX_HOME': str(self.codex_home),
            'CODEX_SUBAGENT_STATE_DIR': str(self.state_dir),
            'CODEX_SUBAGENT_PLUGIN_CONFIG': str(self.base / 'absent.json'),
        }):
            return Service().call({'name': tool, 'arguments': fields}, VERSIONS[-1])

    def refresh_result(self, run, **updates):
        result = read_json(run / 'result.json')
        write_json(run / 'result.json', {**result, **updates})
        return result['run_id']

    def test_p0_unbound_view_does_not_consult_recent_hook_or_private_history(self):
        record_hook_pre_tool_use(self.state_dir, self.make_dispatch('conv-B'))
        with patch('runner.monitor._parse_rollout_history') as history, \
             patch('runner.monitor.safe_read_text') as read_payload:
            snap = self.panel_call({'action': 'snapshot'})['structuredContent']
        self.assertEqual(snap['active_conversation_id'], '')
        self.assertEqual(snap['active_conversation_source'], 'none')
        self.assertEqual(snap['runs'], [])
        self.assertEqual(snap['review']['binding'], 'unbound')
        self.assertEqual(snap['review']['runs'], [])
        history.assert_not_called()
        read_payload.assert_not_called()

    def test_p0_same_codex_thread_does_not_merge_other_conversations(self):
        self.refresh_result(self.run_conv_b, thread_id=self.sub_thread,
                            final_message='Private conversation B answer', status='running',
                            worker_pid=os.getpid(), worker_birth=process_birth(os.getpid()))
        self.refresh_result(self.run_live, status='ok')
        (self.run_conv_b / 'prompt.md').write_text('Private conversation B request', encoding='utf-8')
        snap = self.panel_call({'action': 'snapshot', 'conversation_id': 'conv-A'})['structuredContent']
        self.assertEqual(snap['review']['binding'], 'bound')
        self.assertEqual(len(snap['runs']), 1)
        self.assertEqual(snap['runs'][0]['run_count'], 2)
        self.assertNotIn('Private conversation B', json.dumps(snap))
        self.assertNotIn(str(self.run_conv_b), json.dumps(snap))
        detail = self.panel_call({'action': 'detail', 'conversation_id': 'conv-A',
                                  'run_dir': str(self.run_conv_a), 'thread_id': self.sub_thread})['structuredContent']
        self.assertEqual(Path(detail['run']['run_dir']), self.run_conv_a)
        self.assertNotIn('Private conversation B', json.dumps(detail))
        self.assertNotIn(str(self.run_conv_b), json.dumps(detail))

    def test_p0_detail_rejects_unbound_cross_conversation_or_mismatched_selectors(self):
        base = {'action': 'detail', 'run_dir': str(self.run_conv_a), 'thread_id': self.sub_thread}
        for fields in (base, {**base, 'conversation_id': 'conv-B'},
                       {**base, 'conversation_id': 'conv-A', 'thread_id': self.unrelated_thread},
                       {**base, 'scope': 'all', 'workdir': str(self.base / 'unrelated')}):
            with self.subTest(fields=fields):
                result = self.panel_call(fields)
                self.assertTrue(result['isError'])
                self.assertNotIn('第一轮已完成修复', json.dumps(result, ensure_ascii=False))
        detail = self.panel_call({**base, 'scope': 'all'})['structuredContent']
        self.assertEqual(Path(detail['run']['run_dir']), self.run_conv_a)

    def test_p0_review_maps_only_exact_run_receipts_and_not_model_text(self):
        first_id = self.refresh_result(self.run_conv_a, status='verification_failed',
            execution={'status': 'completed'}, pending_reconciliation=True,
            verification={'status': 'failed', 'checks': [{'status': 'failed', 'exit_code': 3},
                          {'status': 'not_run'}], 'errors': ['private verifier output']},
            final_message='private answer', changed_files=['src/a.py'])
        later_id = self.refresh_result(self.run_live, status='ok', execution={'status': 'completed'},
                                       verification={'status': 'not_configured'})
        snap = self.panel_call({'action': 'snapshot', 'conversation_id': 'conv-A'})['structuredContent']
        self.assertEqual(snap['review']['schema_version'], 1)
        evidence = {row['run_id']: row for row in snap['review']['runs']}
        self.assertEqual(set(evidence), {first_id, later_id})
        self.assertEqual(evidence[first_id]['execution_status'], 'completed')
        self.assertEqual(evidence[first_id]['verification_status'], 'failed')
        self.assertEqual(evidence[first_id]['checks'], {'passed': 0, 'failed': 1, 'not_run': 1})
        self.assertTrue(evidence[first_id]['pending_reconciliation'])
        self.assertEqual(evidence[later_id]['verification_status'], 'not_configured')
        self.assertNotIn('private', json.dumps(snap['review']))
        detail = self.panel_call({'action': 'detail', 'conversation_id': 'conv-A',
                                  'run_dir': str(self.run_conv_a), 'thread_id': self.sub_thread})['structuredContent']
        self.assertEqual(detail['review']['runs'], [evidence[first_id]])

    def test_p0_read_queries_do_not_write_state_or_claim_request_only_owner(self):
        run, req = self.make_pending_run('local-without-owner')
        write_json(run / 'request.json', {**req, 'conversation_id': 'conv-A'})
        state = lambda: {str(p.relative_to(self.state_dir)): p.read_bytes()
                         for p in self.state_dir.rglob('*') if p.is_file()}
        before = state()
        for scope in ('current', 'all'):
            snap = self.panel_call({'action': 'snapshot', 'scope': scope,
                                    'conversation_id': 'conv-A'})['structuredContent']
            rows = [r for r in snap['runs'] if r['run_dir'] == str(run)]
            if scope == 'current':
                self.assertEqual(rows, [])
            else:
                self.assertEqual(rows[0]['conversation_id'], '')
        self.assertEqual(state(), before)

    def test_p0_followup_rejects_unbound_or_conflicting_target_before_any_write(self):
        source = Service()
        target = {'scope': 'current', 'conversation_id': 'conv-A', 'run_dir': str(self.run_conv_a),
                  'thread_id': self.sub_thread, 'workdir': str(self.base / 'repo'), 'prompt': 'continue'}
        defaults = {'defaultSandbox': 'workspace-write'}
        with patch('mcp_server.codex_home_dir', return_value=self.codex_home), \
             patch('mcp_server.writer_lock_status', return_value='locked'), \
             patch('mcp_server.queue_codex_message') as queue, patch.object(source, 'submit') as submit:
            for fields in ({**target, 'conversation_id': ''},
                           {**target, 'conversation_id': 'conv-B'},
                           {**target, 'thread_id': self.unrelated_thread},
                           {**target, 'workdir': str(self.base)}):
                with self.subTest(fields=fields), self.assertRaises(ValueError):
                    source.panel_send(fields, defaults, self.state_dir)
            self.refresh_result(self.run_conv_b, thread_id=self.sub_thread)
            with self.assertRaisesRegex(ValueError, 'multiple panel scopes'):
                source.panel_send(target, defaults, self.state_dir)
            queue.assert_not_called()
            submit.assert_not_called()

    def test_p0_launch_is_current_summary_only(self):
        args = {'conversation_id': 'conv-A', 'run_dir': str(self.run_conv_a), 'thread_id': self.sub_thread}
        with patch('mcp_server.read_session_detail') as private_detail:
            self.assertTrue(self.panel_call({**args, 'scope': 'all'}, 'codex_panel')['isError'])
            content = self.panel_call(args, 'codex_panel')['structuredContent']
            self.assertEqual(content['snapshot']['review']['binding'], 'bound')
            self.assertIsNone(content['detail'])
            private_detail.assert_not_called()

    def test_p0_queue_preserves_scope_and_refuses_desktop_network_expansion(self):
        path = self.run_conv_a / 'request.json'
        write_json(path, {**read_json(path), 'sandbox': 'read-only'})
        target = {
            'scope': 'all', 'run_dir': str(self.run_conv_a), 'thread_id': self.sub_thread,
            'mode': 'queue', 'sandbox': 'read-only', 'prompt': 'follow-up',
        }
        with closing(sqlite3.connect(self.codex_home / 'state_5.sqlite')) as db, db:
            db.execute('UPDATE threads SET sandbox_policy=? WHERE id=?',
                       (json.dumps({'type': 'read-only', 'network_access': True}), self.sub_thread))
        with patch('mcp_server.queue_codex_message', return_value={'ok': True}) as queue:
            self.assertTrue(self.panel_call(target, 'codex_panel_send')['isError'])
            self.assertTrue(self.panel_call({**target, 'sandbox': 'workspace-write'}, 'codex_panel_send')['isError'])
            queue.assert_not_called()
            with closing(sqlite3.connect(self.codex_home / 'state_5.sqlite')) as db, db:
                db.execute('UPDATE threads SET sandbox_policy=? WHERE id=?',
                           (json.dumps({'type': 'read-only'}), self.sub_thread))
            self.assertFalse(self.panel_call(target, 'codex_panel_send')['isError'])
            queue.assert_called_once()
            self.assertEqual(queue.call_args.args[1], self.sub_thread)

    def test_p0_idempotent_retry_cannot_bind_a_different_run_id(self):
        record_hook_pre_tool_use(self.state_dir, self.make_dispatch('conv-A', task_id='reused-job'))
        _, existing = self.make_pending_run('original-identity', task_id='reused-job')
        self.assertEqual(link_submitted_run(self.state_dir, {**existing, 'run_id': 'new-candidate'}, 'same prompt'), '')
        self.assertEqual(link_submitted_run(self.state_dir, existing, 'same prompt'), 'conv-A')

    def test_current_scope_vs_manual_all_excludes_unrelated_desktop_sessions(self):
        snap_a = collect_monitor_snapshot(self.state_dir, codex_home=self.codex_home, scope='current', conversation_id='conv-A')
        self.assertEqual(snap_a['scope'], 'current')
        # Two runs on the same Codex thread collapse into ONE sidebar session (Codex Desktop: 1 row = 1 thread)
        self.assertEqual(snap_a['counts']['current_subagents'], 1)
        self.assertEqual(snap_a['counts']['all_subagents'], 0)
        self.assertEqual([Path(r['run_dir']) for r in snap_a['runs']], [self.run_live])
        self.assertEqual(snap_a['runs'][0]['run_count'], 2)
        self.assertTrue(snap_a['runs'][0]['active'])
        # Unrelated Codex Desktop thread must NEVER enter the subagent list even in scope='all'
        snap_all = collect_monitor_snapshot(self.state_dir, codex_home=self.codex_home, scope='all', conversation_id='conv-A')
        self.assertEqual(len(snap_all['runs']), 2)
        all_tids = {r['thread_id'] for r in snap_all['runs']}
        self.assertNotIn(self.unrelated_thread, all_tids)
        self.assertEqual(len(all_tids), 2)
        serialized = json.dumps(snap_all, ensure_ascii=False)
        self.assertNotIn('无关桌面端普通对话', serialized)
        self.assertNotIn('supersecrettoken', serialized)

    def test_desktop_followup_turns_and_queue_are_synced(self):
        rollout = next((self.codex_home / 'sessions').rglob('*.jsonl'))
        now = time.time()
        iso = lambda ts: datetime.fromtimestamp(ts, timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.000Z')
        with rollout.open('a', encoding='utf-8') as fh:
            fh.write(json.dumps({'timestamp': iso(now - 3), 'type': 'event_msg', 'payload': {
                'type': 'task_started', 'turn_id': 'desk-1', 'started_at': int(now - 3),
                'turn_attribution': {'turn_trigger': 'composer'}}}) + '\n')
            fh.write(json.dumps({'timestamp': iso(now - 3), 'type': 'event_msg', 'payload': {
                'type': 'item_completed', 'turn_id': 'desk-1',
                'item': {'type': 'UserMessage', 'content': [{'type': 'text', 'text': '桌面端追问：下一步做什么'}]}}}) + '\n')
            fh.write(json.dumps({'timestamp': iso(now - 1), 'type': 'event_msg', 'payload': {
                'type': 'task_complete', 'turn_id': 'desk-1', 'completed_at': int(now - 1),
                'last_agent_message': '先跑 [日志](</C:/repo/a b.log>) 再说'}}) + '\n')
        qdb = sqlite3.connect(self.codex_home / 'queue_1.sqlite')
        qdb.execute('CREATE TABLE queued_items (id TEXT PRIMARY KEY, thread_id TEXT, payload_json TEXT, queue_order INTEGER, created_at_ms INTEGER, updated_at_ms INTEGER)')
        qdb.execute('INSERT INTO queued_items VALUES (?,?,?,?,?,?)', ('q1', self.sub_thread,
                    json.dumps({'UserInput': {'content': [{'type': 'text', 'text': '排队的介入消息'}]}}), 0, int(now * 1000), int(now * 1000)))
        qdb.commit()
        qdb.close()

        detail = read_session_detail(self.state_dir, codex_home=self.codex_home, scope='all', thread_id=self.sub_thread)
        prompts = [t['user_prompt'] for t in detail['turns']]
        self.assertEqual(len(detail['turns']), 3)
        self.assertEqual(prompts[-1], '桌面端追问：下一步做什么')
        self.assertEqual(detail['turns'][-1]['source'], 'desktop')
        self.assertIn('日志', detail['turns'][-1]['assistant_reply'])
        self.assertEqual([q['text'] for q in detail['queued_items']], ['排队的介入消息'])
        self.assertEqual(detail['run']['queued_count'], 1)

    def test_harness_turns_hide_completed_reasoning_and_preserve_live_reasoning(self):
        detail = read_session_detail(self.state_dir, codex_home=self.codex_home,
                                     conversation_id='conv-A', thread_id=self.sub_thread)
        self.assertEqual(len(detail['turns']), 2)
        t1, t2 = detail['turns']
        # Turn 1 is completed: reasoning hidden, prompt cleaned of scaffolding, secrets redacted
        self.assertEqual(t1['status'], 'ok')
        self.assertEqual(t1['reasoning'], '')
        self.assertNotIn('Put exported deliverables', t1['user_prompt'])
        self.assertNotIn('sk-secret1234567890', t1['user_prompt'])
        self.assertIn('第一轮已完成修复', t1['assistant_reply'])
        self.assertEqual(t1['steps'][0]['summary'], 'pytest tests/auth')
        self.assertEqual(t1['steps'][0]['exit_code'], 0)
        # Turn 2 is live running: active reasoning visible, live command step captured
        self.assertTrue(t2['active'])
        self.assertEqual(t2['reasoning'], '正在检查锁边界')
        self.assertEqual(t2['steps'][0]['summary'], 'python -m unittest')
        self.assertEqual(t2['steps'][0]['status'], 'running')
        with self.assertRaises(ValueError):
            read_session_detail(self.state_dir, codex_home=self.codex_home, run_dir=str(self.base))

    def test_pre_hook_binds_exact_dispatch_without_inferring_view(self):
        os.environ['CODEX_SUBAGENT_STATE_DIR'] = str(self.state_dir)
        os.environ['CODEX_SUBAGENT_PLUGIN_CONFIG'] = str(self.base / 'absent.json')
        try:
            hook_handle('SessionStart', {'conversationId': 'unrelated-chat', 'cwd': str(self.base / 'repo')})
            hook_handle('PreToolUse', {
                'conversationId': 'conv-hook',
                'cwd': str(self.base / 'repo'),
                'toolCall': {
                    'name': 'call_mcp_tool',
                    'args': {
                        'ServerName': 'antigravity-efficiency_codex',
                        'ToolName': 'codex_start',
                        'Arguments': {'workdir': str(self.base / 'repo'), 'lane': 'ui', 'task': '重做 UI'},
                    },
                },
            })
            run_new = self.state_dir / 'runs' / '20261201T030300Z-dddd12345678'
            run_new.mkdir(parents=True)
            req = {'run_id': 'dddd1234', 'run_dir': str(run_new), 'workdir': str(self.base / 'repo'), 'lane': 'ui', 'created_at': time.time()}
            write_json(run_new / 'request.json', req)
            write_json(run_new / 'result.json', {'run_id': 'dddd1234', 'run_dir': str(run_new), 'status': 'ok', 'final_message': '完成'})
            (run_new / 'prompt.md').write_text('重做 UI', encoding='utf-8')
            bound = link_submitted_run(self.state_dir, req, '重做 UI')
            self.assertEqual(bound, 'conv-hook')
            self.assertEqual(collect_monitor_snapshot(self.state_dir, codex_home=self.codex_home)['runs'], [])
            snap = collect_monitor_snapshot(self.state_dir, codex_home=self.codex_home, conversation_id='conv-hook')
            self.assertEqual(snap['active_conversation_id'], 'conv-hook')
            self.assertEqual([Path(r['run_dir']) for r in snap['runs']], [run_new])
        finally:
            os.environ.pop('CODEX_SUBAGENT_STATE_DIR', None)
            os.environ.pop('CODEX_SUBAGENT_PLUGIN_CONFIG', None)

    def make_dispatch(self, conversation, *, task_id='', task='same prompt', tool='codex_start'):
        args = {'workdir': str(self.base / 'repo'), 'lane': 'ui', 'task': task}
        if task_id:
            args['task_id'] = task_id
        return {
            'conversationId': conversation, 'cwd': args['workdir'],
            'toolCall': {'name': 'call_mcp_tool', 'args': {
                'ServerName': 'antigravity-efficiency_codex', 'ToolName': tool,
                'Arguments': args,
            }},
        }

    def make_pending_run(self, name, *, task_id='', task='same prompt', workdir=None,
                         diff_stat=None, changed_files=None):
        run = self.state_dir / 'runs' / name
        run.mkdir()
        req = {'run_dir': str(run), 'run_id': name, 'created_at': time.time(),
               'workdir': str(workdir or self.base / 'repo'), 'lane': 'ui', 'task_id': task_id}
        write_json(run / 'request.json', req)
        write_json(run / 'result.json', {
            'run_id': name, 'status': 'ok', 'changed_files': changed_files or [],
            'diff_stat': diff_stat or {},
        })
        (run / 'prompt.md').write_text(task, encoding='utf-8')
        return run, req

    def test_task_id_beats_newer_same_workspace_and_lane(self):
        record_hook_pre_tool_use(self.state_dir, self.make_dispatch('conv-A', task_id='job-a'))
        record_hook_pre_tool_use(self.state_dir, self.make_dispatch('conv-B', task_id='job-b'))
        _, req = self.make_pending_run('job-a', task_id='job-a')
        self.assertEqual(link_submitted_run(self.state_dir, req, 'same prompt'), 'conv-A')

    def test_distinct_task_ids_do_not_fall_back_to_identical_prompts(self):
        record_hook_pre_tool_use(self.state_dir, self.make_dispatch('conv-A', task_id='job-a'))
        _, req = self.make_pending_run('unrelated-job', task_id='different-id')
        self.assertEqual(link_submitted_run(self.state_dir, req, 'same prompt'), '')

    def test_multiple_identical_pending_calls_are_not_assigned(self):
        record_hook_pre_tool_use(self.state_dir, self.make_dispatch('conv-A'))
        record_hook_pre_tool_use(self.state_dir, self.make_dispatch('conv-B'))
        _, req = self.make_pending_run('ambiguous-job')
        self.assertEqual(link_submitted_run(self.state_dir, req, 'same prompt'), '')

    def test_same_workspace_and_lane_are_not_enough_to_infer_owner(self):
        record_hook_pre_tool_use(self.state_dir, self.make_dispatch('conv-A', task='different prompt'))
        _, req = self.make_pending_run('unrelated-job')
        self.assertEqual(link_submitted_run(self.state_dir, req, 'same prompt'), '')

    def test_post_hook_cannot_assign_unrelated_runs(self):
        r1, _ = self.make_pending_run('r1', task_id='job-a')
        r2, _ = self.make_pending_run('r2', task_id='job-b')
        for tool in ('codex_status', 'codex_start'):
            with self.subTest(tool=tool):
                with patch.dict(os.environ, {'CODEX_SUBAGENT_STATE_DIR': str(self.state_dir),
                                             'CODEX_SUBAGENT_PLUGIN_CONFIG': str(self.base / 'absent.json')}):
                    hook_handle('PostToolUse', self.make_dispatch('conv-A', tool=tool))
                snap = collect_monitor_snapshot(self.state_dir, codex_home=self.codex_home,
                                                scope='current', conversation_id='conv-A')
                self.assertTrue({str(r1), str(r2)}.isdisjoint(r['run_dir'] for r in snap['runs']))

    def test_git_evidence_paths_are_relative_to_repo_root_not_run_workdir(self):
        top = self.base / 'repo'
        leaf = top / 'apps' / 'web'
        leaf.mkdir(parents=True)
        run, _ = self.make_pending_run('git-change', workdir=leaf, changed_files=['apps/web/main.ts'],
                                      diff_stat={'source': 'git_snapshots', 'path_base': str(top)})
        details = read_session_detail(self.state_dir, codex_home=self.codex_home, scope='all', run_dir=str(run))
        self.assertEqual(details['changed_files'], [
            {'path': 'apps/web/main.ts', 'uri': (leaf / 'main.ts').as_uri()},
        ])

    def test_event_evidence_paths_keep_the_run_workdir(self):
        leaf = self.base / 'repo' / 'apps' / 'web'
        leaf.mkdir(parents=True)
        run, _ = self.make_pending_run('event-change', workdir=leaf, changed_files=['main.ts'],
                                      diff_stat={'source': 'file_change_events'})
        details = read_session_detail(self.state_dir, codex_home=self.codex_home, scope='all', run_dir=str(run))
        self.assertEqual(details['changed_files'], [{'path': 'main.ts', 'uri': (leaf / 'main.ts').as_uri()}])

    def test_manual_all_followup_preserves_verified_owner_not_current_chat(self):
        service = Service()
        with patch('mcp_server.codex_home_dir', return_value=self.codex_home), \
             patch.object(service, 'submit', return_value={'accepted': True}) as submit:
            hook_handle_payload = self.make_dispatch('unrelated-active-chat', tool='codex_status')
            record_hook_pre_tool_use(self.state_dir, hook_handle_payload)
            fields = {'scope': 'all', 'run_dir': str(self.run_conv_a), 'thread_id': self.sub_thread,
                      'prompt': 'follow up', 'sandbox': 'read-only'}
            service.panel_send(fields, {'defaultSandbox': 'workspace-write'}, self.state_dir)
            submit_fields = submit.call_args.args[1]
            self.assertEqual(submit_fields['conversation_id'], 'conv-A')
            self.assertEqual(submit_fields['sandbox'], 'read-only')
            with self.assertRaises(ValueError):
                service.panel_send({**fields, 'conversation_id': 'other-chat'},
                                   {'defaultSandbox': 'workspace-write'}, self.state_dir)

    def test_anonymous_panel_send_cannot_claim_pending_hook(self):
        record_hook_pre_tool_use(self.state_dir, self.make_dispatch('conv-A'))
        _, req = self.make_pending_run('anonymous')
        self.assertEqual(link_submitted_run(self.state_dir, req, 'same prompt',
                                            explicit_conversation_id=None), '')

    def test_single_line_title_and_mcp_protocol(self):
        self.assertEqual(extract_single_line_title('# Task\n## My request:\n完成核心设计\n细节很多'), '完成核心设计')
        html = render_monitor_html(ROOT)
        self.assertIn('window.__MCP_EXT_APPS__=', html)
        self.assertNotIn('marquee-pan', html)
        self.assertIn('data-narrow-view', html)
        self.assertIn('codex-dot', html)
        self.assertIn('composerInput', html)
        self.assertIn('codex_panel_send', html)
        self.assertIn('data-file-uri', html)
        env = {
            **os.environ,
            'CODEX_HOME': str(self.codex_home),
            'CODEX_SUBAGENT_STATE_DIR': str(self.state_dir),
            'CODEX_SUBAGENT_PLUGIN_CONFIG': str(self.base / 'absent.json'),
        }
        calls = [
            {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {'protocolVersion': VERSIONS[-1]}},
            {'jsonrpc': '2.0', 'method': 'notifications/initialized'},
            {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call', 'params': {'name': 'codex_panel', 'arguments': {'scope': 'current', 'conversation_id': 'conv-B'}}},
            {'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call', 'params': {'name': 'codex_panel_data', 'arguments': {'action': 'snapshot', 'scope': 'all'}}},
            {'jsonrpc': '2.0', 'id': 4, 'method': 'resources/read', 'params': {'uri': PANEL_URI}},
        ]
        proc = subprocess.run(
            [sys.executable, '-B', str(ROOT / 'scripts/mcp_server.py')],
            input=''.join(json.dumps(c) + '\n' for c in calls).encode('utf-8'),
            env=env, capture_output=True, timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rows = {row['id']: row for row in map(json.loads, proc.stdout.splitlines())}
        self.assertEqual(rows[2]['result']['structuredContent']['snapshot']['counts']['visible_subagents'], 1)
        self.assertEqual(rows[3]['result']['structuredContent']['counts']['visible_subagents'], 2)
        self.assertEqual(rows[4]['result']['contents'][0]['mimeType'], 'text/html;profile=mcp-app')

    def test_list_desktop_threads_excludes_subagent_sources(self):
        with closing(sqlite3.connect(self.codex_home / 'state_5.sqlite')) as db, db:
            db.execute(
                '''INSERT INTO threads (id, rollout_path, created_at, updated_at, source, model_provider, cwd, title,
                   sandbox_policy, approval_mode, tokens_used, archived, first_user_message, model, reasoning_effort,
                   thread_source, name, project_id, originator) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                ('internal-guardian-1', '', 100, 9999999999, '{"subagent":"review"}', 'openai', str(self.base / 'repo'),
                 'Guardian review', '{"type":"read-only"}', 'never', 100, 0, 'Guardian review', 'gpt-6.2-sol', 'low',
                 'subagent', 'Guardian review', None, 'codex_exec'),
            )
        rows = list_desktop_threads_for_workdir(self.codex_home, workdir=str(self.base / 'repo'), limit=20)
        ids = [r['thread_id'] for r in rows]
        self.assertIn(self.sub_thread, ids)
        self.assertNotIn('internal-guardian-1', ids)
