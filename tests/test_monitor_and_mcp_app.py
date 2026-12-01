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

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
from mcp_server import PANEL_URI, Service, VERSIONS
from plugin_hooks import handle as hook_handle
from runner.monitor import (
    collect_monitor_snapshot,
    extract_single_line_title,
    link_submitted_run,
    read_session_detail,
    render_monitor_html,
)
from runner.processes import process_birth
from runner.store import write_json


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

        link_submitted_run(self.state_dir, {'run_dir': str(self.run_conv_a), 'run_id': 'aaaa1234', 'workdir': str(self.base / 'repo'), 'created_at': time.time() - 120}, 'a', explicit_conversation_id='conv-A')
        link_submitted_run(self.state_dir, {'run_dir': str(self.run_live), 'run_id': 'cccc1234', 'workdir': str(self.base / 'repo'), 'created_at': time.time() - 5}, 'c', explicit_conversation_id='conv-A')
        link_submitted_run(self.state_dir, {'run_dir': str(self.run_conv_b), 'run_id': 'bbbb1234', 'workdir': str(self.base / 'repo'), 'created_at': time.time() - 60}, 'b', explicit_conversation_id='conv-B')

    def test_current_scope_vs_manual_all_excludes_unrelated_desktop_sessions(self):
        snap_a = collect_monitor_snapshot(self.state_dir, codex_home=self.codex_home, scope='current', conversation_id='conv-A')
        self.assertEqual(snap_a['scope'], 'current')
        # Two runs on the same Codex thread collapse into ONE sidebar session (Codex Desktop: 1 row = 1 thread)
        self.assertEqual(snap_a['counts']['current_subagents'], 1)
        self.assertEqual(snap_a['counts']['all_subagents'], 2)
        self.assertEqual([r['run_dir'] for r in snap_a['runs']], [str(self.run_live)])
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

        detail = read_session_detail(self.state_dir, codex_home=self.codex_home, thread_id=self.sub_thread)
        prompts = [t['user_prompt'] for t in detail['turns']]
        self.assertEqual(len(detail['turns']), 3)
        self.assertEqual(prompts[-1], '桌面端追问：下一步做什么')
        self.assertEqual(detail['turns'][-1]['source'], 'desktop')
        self.assertIn('日志', detail['turns'][-1]['assistant_reply'])
        self.assertEqual([q['text'] for q in detail['queued_items']], ['排队的介入消息'])
        self.assertEqual(detail['run']['queued_count'], 1)

    def test_harness_turns_hide_completed_reasoning_and_preserve_live_reasoning(self):
        detail = read_session_detail(self.state_dir, codex_home=self.codex_home, thread_id=self.sub_thread)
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

    def test_hook_pre_post_and_session_start_bind_conversation_automatically(self):
        os.environ['CODEX_SUBAGENT_STATE_DIR'] = str(self.state_dir)
        os.environ['CODEX_SUBAGENT_PLUGIN_CONFIG'] = str(self.base / 'absent.json')
        try:
            hook_handle('SessionStart', {'conversationId': 'conv-hook', 'lastUserInput': '请用 Codex 重构', 'cwd': str(self.base / 'repo')})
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
            snap = collect_monitor_snapshot(self.state_dir, codex_home=self.codex_home, scope='current')
            self.assertEqual(snap['active_conversation_id'], 'conv-hook')
            self.assertEqual([r['run_dir'] for r in snap['runs']], [str(run_new)])
        finally:
            os.environ.pop('CODEX_SUBAGENT_STATE_DIR', None)
            os.environ.pop('CODEX_SUBAGENT_PLUGIN_CONFIG', None)

    def test_single_line_title_and_mcp_protocol(self):
        self.assertEqual(extract_single_line_title('# Task\n## My request:\n完成核心设计\n细节很多'), '完成核心设计')
        html = render_monitor_html(ROOT)
        self.assertIn('window.__MCP_EXT_APPS__=', html)
        self.assertIn('marquee-pan', html)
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
