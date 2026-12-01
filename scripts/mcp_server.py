#!/usr/bin/env python
"""Local MCP stdio transport for the standard-library Codex runner."""
from concurrent.futures import ThreadPoolExecutor
import json
import logging
from pathlib import Path
import sqlite3
import sys
import threading
import time

sys.dont_write_bytecode = True
from runner import VERSION, cli
from runner.dispatch import list_threads, read_state, state_dir, tables as dispatch_tables
from runner.monitor import (
    _lookup_codex_metadata_by_threads,
    codex_home_dir,
    collect_monitor_snapshot,
    detect_active_conversation,
    enrich_thread_with_desktop,
    format_panel_summary_text,
    normalize_fs_path,
    queue_codex_message,
    read_session_detail,
    render_monitor_html,
    safe_read_json,
    writer_lock_status,
)
from runner.plugin_config import load_config, redact
from runner.store import TERMINAL, plain_directory
from runner.task_state import ACTIONS, FIELDS, Tasks

VERSIONS = ('2024-11-05', '2025-03-26', '2025-06-18', '2025-11-25')
PANEL_URI = 'ui://antigravity-efficiency/monitor.html'
PANEL_MIME = 'text/html;profile=mcp-app'
LINE_LIMIT = 1024 * 1024
STRING = {'type': 'string', 'minLength': 1}
OPTIONAL_STRING = {'type': 'string'}
BOOL = {'type': 'boolean'}
STRINGS = {'type': 'array', 'items': STRING}


def integer(minimum, maximum):
    return {'type': 'integer', 'minimum': minimum, 'maximum': maximum}


def choice(values):
    return {**STRING, 'enum': list(values)}


RUN_FIELDS = {
    'workdir': STRING, 'task': STRING, 'sandbox': choice(('workspace-write', 'read-only')),
    'effort': choice(cli.EFFORT_BUDGET), 'model': STRING, 'resume': STRING, 'lane': STRING,
    'task_id': STRING, 'conversation_id': OPTIONAL_STRING, 'timeout': integer(1, 3600), 'add_dirs': STRINGS,
    'checks': {'type': 'array', 'items': STRINGS}, 'required_files': STRINGS,
    'backend': choice(('cli', 'sdk')),
}
RUN_PATH = {'run_dir': STRING}


PANEL_FIELDS = {
    'scope': choice(('current', 'all')),
    'conversation_id': OPTIONAL_STRING,
    'workdir': OPTIONAL_STRING,
    'run_dir': OPTIONAL_STRING,
    'thread_id': OPTIONAL_STRING,
    'search': OPTIONAL_STRING,
    'limit': integer(1, 100),
}
PANEL_DATA_FIELDS = {
    'action': choice(('snapshot', 'detail')),
    **PANEL_FIELDS,
}
PANEL_SEND_FIELDS = {
    'prompt': STRING,
    'thread_id': OPTIONAL_STRING,
    'run_dir': OPTIONAL_STRING,
    'workdir': OPTIONAL_STRING,
    'mode': choice(('auto', 'queue', 'resume')),
    'sandbox': choice(('workspace-write', 'read-only')),
    'conversation_id': OPTIONAL_STRING,
}
PANEL_META = {
    'ui': {'resourceUri': PANEL_URI, 'visibility': ['model', 'app']},
    'com.google.antigravity/ui': {
        'entrypoints': [
            {'type': 'aux_pane', 'title': 'Codex 监控'},
            {'type': 'global', 'title': 'Codex 监控'},
        ]
    },
}
PANEL_DATA_META = {'ui': {'resourceUri': PANEL_URI, 'visibility': ['app']}}
APP_VISIBLE_META = {'ui': {'visibility': ['model', 'app']}}


def definition(name, description, properties, required=(), readonly=False, meta=None):
    spec = {
        'name': name,
        'description': description,
        'inputSchema': {
            'type': 'object',
            'properties': properties,
            'required': list(required),
            'additionalProperties': False,
        },
        'annotations': {'readOnlyHint': readonly, 'openWorldHint': False},
    }
    if meta is not None:
        spec['_meta'] = meta
    return spec


TOOLS = {tool['name']: tool for tool in (
    definition('codex_run', '同步执行 Codex 任务，返回验收回执。', RUN_FIELDS, ('workdir', 'task')),
    definition('codex_start', '后台派发 Codex 任务，返回接单回执。', RUN_FIELDS, ('workdir', 'task')),
    definition('codex_wait', '有界等待。超时后原任务继续运行。', {**RUN_PATH, 'timeout': integer(0, 300)}, RUN_PATH, True),
    definition('codex_status', '查询运行状态和进度。', RUN_PATH, RUN_PATH, True),
    definition('codex_cancel', '请求取消指定运行并保留进度。', RUN_PATH, RUN_PATH, meta=APP_VISIBLE_META),
    definition('codex_list_threads', '列出已登记的 Codex 线程。', {'workdir': STRING, 'limit': integer(1, 1000)}, readonly=True),
    definition('codex_doctor', '检查插件、配置和本地 Codex CLI。', {'refresh': BOOL}, readonly=True),
    definition('codex_task_state', '显式管理会话的持续执行状态。',
               {'action': choice(sorted(ACTIONS)), 'conversation_id': STRING, 'goal': STRING,
                **dict.fromkeys(FIELDS, STRINGS), 'max_continuations': integer(0, 10000)},
               ('action', 'conversation_id')),
    definition('codex_config', '只读查询生效配置。', {}, readonly=True),
    definition('codex_panel', '打开 Codex 子 Agent 监控侧边栏（默认仅显示当前 Antigravity 会话子 Agent，支持手动切换全部）。', PANEL_FIELDS, readonly=True, meta=PANEL_META),
    definition('codex_panel_data', '仅供监控面板 UI 轮询读取子 Agent 实时状态与 Harness 会话详情。', PANEL_DATA_FIELDS, ('action',), readonly=True, meta=PANEL_DATA_META),
    definition('codex_panel_send', '仅供监控面板底栏输入框在不抢锁的前提下介入子 Agent 会话。', PANEL_SEND_FIELDS, ('prompt',), readonly=False, meta=PANEL_DATA_META),
)}


def validate(value, spec):
    kind = spec['type']
    if kind == 'object':
        if (not isinstance(value, dict) or value.keys() - spec['properties'].keys()
                or set(spec['required']) - value.keys()):
            raise ValueError('invalid tool argument names or missing required arguments')
        for key, child in value.items():
            try:
                validate(child, spec['properties'][key])
            except ValueError as exc:
                raise ValueError(f'invalid argument {key}') from exc
    elif kind == 'string':
        if not isinstance(value, str) or '\0' in value or (
                spec.get('minLength', 0) >= 1 and not value.strip()) or (
                'enum' in spec and value not in spec['enum']):
            raise ValueError('invalid string')
    elif kind == 'integer':
        if type(value) is not int or not spec['minimum'] <= value <= spec['maximum']:
            raise ValueError('integer outside supported range')
    elif kind == 'boolean' and type(value) is not bool:
        raise ValueError('expected boolean')
    elif kind == 'array':
        if not isinstance(value, list) or len(value) > 256:
            raise ValueError('invalid array')
        for item in value:
            validate(item, spec['items'])


def shared_run(raw, shared):
    run = plain_directory(Path(raw).absolute())
    if run.parent != (shared / 'runs').resolve():
        raise ValueError('use a run_dir from the configured shared dispatcher')
    for filename in ('request.json', 'result.json'):
        path = run / filename
        if not path.is_file() or path.resolve() != path:
            raise ValueError('invalid run directory')
    return run


class Service:
    def __init__(self):
        self.diagnostics = None
        self.diagnostics_lock = threading.Lock()
        self.closed = threading.Event()

    def doctor(self, refresh):
        from doctor import diagnose
        with self.diagnostics_lock:
            if not refresh and self.diagnostics and time.monotonic() - self.diagnostics[0] < 60:
                return self.diagnostics[1]
            result = diagnose()
            self.diagnostics = time.monotonic(), result
            return result

    def tool(self, name, fields, loaded=None):
        validate(fields, TOOLS[name]['inputSchema'])
        if name == 'codex_doctor':
            return self.doctor(fields.get('refresh', False))
        config, path = loaded if loaded is not None else load_config()
        defaults = config['codex']
        shared = state_dir(defaults['stateDir'] or None)
        if name == 'codex_config':
            return {'config': config, 'config_path': str(path), 'state_dir': str(shared)}
        if name == 'codex_task_state':
            args = dict(fields)
            action, conversation = args.pop('action'), args.pop('conversation_id')
            state = Tasks().command(action, conversation, config['continuousExecution'], **args)
            return {'state': state}
        if name == 'codex_list_threads':
            workdir = cli.absolute(fields['workdir']) if fields.get('workdir') else None
            rows = list_threads(shared, workdir, fields.get('limit', 20))
            enriched = []
            for row in rows:
                extra = enrich_thread_with_desktop(
                    shared, row.get('thread_id'),
                    baseline_updated_at=float(row.get('updated_at') or 0.0),
                )
                enriched.append({**row, **extra})
            return {'threads': enriched}
        if name == 'codex_panel':
            workdir = cli.absolute(fields['workdir']) if (fields.get('workdir') or '').strip() else None
            snap = collect_monitor_snapshot(
                shared,
                scope=fields.get('scope') or 'current',
                conversation_id=fields.get('conversation_id') or '',
                workdir=str(workdir) if workdir else None,
                search=fields.get('search', ''),
                limit=fields.get('limit', 40),
            )
            detail = None
            if (fields.get('run_dir') or '').strip() or (fields.get('thread_id') or '').strip():
                detail = read_session_detail(
                    shared,
                    run_dir=fields.get('run_dir') or None,
                    thread_id=fields.get('thread_id') or None,
                )
            return {'snapshot': snap, 'detail': detail}
        if name == 'codex_panel_data':
            action = fields['action']
            if action == 'snapshot':
                workdir = cli.absolute(fields['workdir']) if (fields.get('workdir') or '').strip() else None
                return collect_monitor_snapshot(
                    shared,
                    scope=fields.get('scope') or 'current',
                    conversation_id=fields.get('conversation_id') or '',
                    workdir=str(workdir) if workdir else None,
                    search=fields.get('search', ''),
                    limit=fields.get('limit', 40),
                )
            return read_session_detail(
                shared,
                run_dir=fields.get('run_dir') or None,
                thread_id=fields.get('thread_id') or None,
            )
        if name == 'codex_panel_send':
            return self.panel_send(fields, defaults, shared)
        if name in {'codex_run', 'codex_start'}:
            return self.submit(name, fields, defaults, shared)
        run = shared_run(fields['run_dir'], shared)
        if name == 'codex_wait':
            return cli.wait_result(run, fields.get('timeout', 60), stop_wait=self.closed)
        if name == 'codex_cancel':
            return cli.cancel_run(run)
        result = cli.read_result(run)
        payload = {key: result[key] for key in ('status','exit_code','run_id','run_dir','thread_id',
                                                'duration_s','progress','pending_reconciliation') if key in result}
        if result.get('thread_id'):
            req = safe_read_json(run / 'request.json', {})
            base_ts = float((req or {}).get('created_at') or 0.0) + float(result.get('duration_s') or 0.0)
            if base_ts <= 0:
                try:
                    base_ts = (run / 'result.json').stat().st_mtime
                except OSError:
                    base_ts = 0.0
            payload.update(enrich_thread_with_desktop(shared, result['thread_id'], baseline_updated_at=base_ts))
        return payload

    def panel_send(self, fields, defaults, shared):
        chome = codex_home_dir()
        tid = (fields.get('thread_id') or '').strip()
        rdir_raw = (fields.get('run_dir') or '').strip()
        latest_req = {}
        if rdir_raw:
            run = shared_run(rdir_raw, shared)
            latest_req = safe_read_json(run / 'request.json', {}) or {}
            res = safe_read_json(run / 'result.json', {}) or {}
            if not tid:
                tid = str(res.get('thread_id') or latest_req.get('resume') or '').strip()
        if not tid:
            raise ValueError('当前子 Agent 尚未生成 thread_id，请等待其启动就绪后再介入。')
        cmeta = _lookup_codex_metadata_by_threads(chome, [tid]).get(tid, {})
        workdir = (
            (fields.get('workdir') or '').strip()
            or normalize_fs_path(latest_req.get('workdir'))
            or cmeta.get('cwd')
            or ''
        )
        lock_state = writer_lock_status(chome, tid)
        mode = fields.get('mode') or 'auto'
        if mode == 'queue' or (mode == 'auto' and lock_state == 'locked'):
            queued = queue_codex_message(
                chome, tid, fields['prompt'],
                workdir=workdir, codex_path=defaults.get('codexPath', ''),
            )
            detail = read_session_detail(shared, codex_home=chome, thread_id=tid, run_dir=rdir_raw or None)
            return {**queued, 'writer_lock': lock_state, 'detail': detail}
        if lock_state == 'locked':
            raise ValueError('Codex 桌面端当前持有该线程写锁，请使用『自动不抢锁』或『Codex 队列』避免抢锁。')
        if not workdir:
            raise ValueError('无法确定工作目录 workdir，不能恢复该子 Agent 会话。')
        active_on_thread = False
        try:
            with read_state(shared) as db:
                if db is not None and 'tickets' in dispatch_tables(db):
                    active_on_thread = bool(db.execute(
                        'SELECT 1 FROM tickets WHERE active=1 AND LOWER(thread)=LOWER(?) LIMIT 1',
                        (tid,),
                    ).fetchone())
        except sqlite3.Error:
            active_on_thread = False
        submit_fields = {
            'workdir': workdir,
            'task': fields['prompt'],
            'resume': tid,
            'sandbox': fields.get('sandbox') or latest_req.get('sandbox') or defaults['defaultSandbox'],
            'conversation_id': (fields.get('conversation_id') or '').strip() or detect_active_conversation(shared)['conversation_id'],
        }
        if latest_req.get('lane'):
            submit_fields['lane'] = latest_req['lane']
        model = latest_req.get('model') or cmeta.get('model') or ''
        if model:
            submit_fields['model'] = model
        effort = latest_req.get('effort') or cmeta.get('reasoning_effort') or ''
        if effort in cli.EFFORT_BUDGET:
            submit_fields['effort'] = effort
        sub = self.submit('codex_start', submit_fields, defaults, shared)
        return {
            **sub,
            'ok': bool(sub.get('accepted', True)),
            'delivery': 'dispatch_queue' if active_on_thread else 'subagent_started',
            'writer_lock': lock_state,
        }

    def submit(self, name, fields, defaults, shared):
        args = cli.parser().parse_args(['run'])
        args.task = fields['task']
        args.state_dir = str(shared)
        args.backend = fields.get('backend', defaults['defaultBackend'])
        args.sandbox = fields.get('sandbox', defaults['defaultSandbox'])
        args.timeout = fields.get('timeout', defaults['defaultTimeoutSeconds'])
        for key in ('workdir', 'effort', 'model', 'resume', 'lane', 'task_id'):
            setattr(args, key, fields.get(key))
        args.add_dir = fields.get('add_dirs', [])
        spec = {'goal': args.task, 'checks': fields.get('checks', []),
                'required_files': fields.get('required_files', [])}
        request, prompt, schema = cli.prepare(args, inline_spec=spec)
        request['max_parallel_lanes'] = defaults['maxParallelLanes']
        run, accepted = cli.submit(
            request, prompt, schema, reap_background=True,
            conversation_id=(fields.get('conversation_id') or '').strip(),
        )
        if name == 'codex_run':
            return cli.wait_result(run, stop_wait=self.closed)
        result = cli.read_result(run)
        return {**{key: result.get(key) for key in ('status','run_id','run_dir','thread_id','errors')},
                'accepted': accepted}

    def call(self, params, version):
        name = params.get('name')
        fields = params.get('arguments', {})
        if not isinstance(name, str) or name not in TOOLS:
            raise ValueError('unknown MCP tool')
        settings = {'level':'info','redactSensitive':True}
        try:
            loaded = None if name == 'codex_doctor' else load_config()
            if loaded:
                settings = loaded[0]['logging']
            result = self.tool(name, fields, loaded)
            failed = result.get('status') in TERMINAL - {'ok'} or result.get('accepted') is False
        except (ValueError, TypeError, OSError, RuntimeError, ImportError, sqlite3.Error) as exc:
            result, failed = {'status': 'error', 'errors': [str(exc)]}, True
        logger = logging.getLogger('codex-subagent.mcp')
        logger.setLevel(settings['level'].upper())
        logger.debug('tool %s finished (error=%s)', name, failed)
        result = redact(result,additional=settings['redactSensitive'])
        if name == 'codex_panel' and not failed and isinstance(result.get('snapshot'), dict):
            text_out = format_panel_summary_text(result['snapshot'])
        else:
            text_out = json.dumps(result, ensure_ascii=False)
        wrapped = {'content': [{'type': 'text', 'text': text_out}],
                   'isError': failed}
        if version >= '2025-06-18':
            wrapped['structuredContent'] = result
        return wrapped


def main():
    logging.basicConfig(stream=sys.stderr)
    lock = threading.Lock()
    service = Service()
    version = VERSIONS[-1]
    # Long waits must leave capacity for cancel/status requests.
    workers = ThreadPoolExecutor(max_workers=16)
    slots = threading.BoundedSemaphore(16)
    long_slots = threading.BoundedSemaphore(10)

    def send(identifier, *, result=None, error=None):
        body = {'jsonrpc': '2.0', 'id': identifier, 'error' if error else 'result': error or result}
        with lock:
            try:
                sys.stdout.buffer.write((json.dumps(body, ensure_ascii=True) + '\n').encode('utf-8'))
                sys.stdout.buffer.flush()
            except BrokenPipeError:
                service.closed.set()

    def invoke(identifier, params, protocol, longer):
        try:
            send(identifier, result=service.call(params, protocol))
        except ValueError:
            send(identifier, error={'code': -32602, 'message': 'Invalid tool call'})
        except Exception:
            send(identifier, error={'code': -32603, 'message': 'Internal error'})
        finally:
            if longer:
                long_slots.release()
            slots.release()

    while raw := sys.stdin.buffer.readline(LINE_LIMIT + 1):
        if len(raw) > LINE_LIMIT:
            while raw and not raw.endswith(b'\n'):
                raw = sys.stdin.buffer.readline(LINE_LIMIT + 1)
            send(None, error={'code': -32700, 'message': 'Message exceeds limit'})
            continue
        try:
            data = json.loads(raw.decode('utf-8'))
        except (ValueError, UnicodeError):
            send(None, error={'code': -32700, 'message': 'Parse error'})
            continue
        if not isinstance(data, dict) or data.get('jsonrpc') != '2.0' or not isinstance(data.get('method'), str):
            send(None, error={'code': -32600, 'message': 'Invalid request'})
            continue
        if 'id' not in data:
            continue
        identifier, method, params = data['id'], data['method'], data.get('params', {})
        if (identifier is not None and type(identifier) not in (int, str)) or not isinstance(params, dict):
            send(identifier if type(identifier) in (int, str) else None,
                 error={'code': -32602, 'message': 'Invalid params'})
        elif method == 'initialize':
            offered = params.get('protocolVersion')
            version = offered if offered in VERSIONS else VERSIONS[-1]
            send(identifier, result={'protocolVersion': version, 'capabilities': {'tools': {}, 'resources': {}},
                                     'serverInfo': {'name': 'antigravity-efficiency', 'version': VERSION}})
        elif method == 'ping':
            send(identifier, result={})
        elif method == 'tools/list':
            send(identifier, result={'tools': list(TOOLS.values())})
        elif method == 'resources/list':
            send(identifier, result={'resources': [{
                'uri': PANEL_URI,
                'name': 'Codex Subagent Monitor',
                'description': '实时监控 Antigravity Codex 子 Agent 状态与桌面端同步会话。',
                'mimeType': PANEL_MIME,
            }]})
        elif method == 'resources/read':
            uri = params.get('uri')
            if uri != PANEL_URI:
                send(identifier, error={'code': -32002, 'message': f'Resource not found: {uri}'})
                continue
            try:
                html = render_monitor_html()
                send(identifier, result={'contents': [{
                    'uri': PANEL_URI,
                    'mimeType': PANEL_MIME,
                    'text': html,
                    '_meta': {'ui': {'prefersBorder': False}},
                }]})
            except Exception:
                send(identifier, error={'code': -32603, 'message': 'Failed to load MCP App UI resource'})
        elif method == 'tools/call':
            longer = params.get('name') in ('codex_run', 'codex_wait')
            if not slots.acquire(blocking=False):
                send(identifier, error={'code': -32000, 'message': 'MCP server is busy'})
                continue
            if longer and not long_slots.acquire(blocking=False):
                slots.release()
                send(identifier, error={'code': -32000, 'message': 'Too many concurrent waits'})
                continue
            workers.submit(invoke, identifier, params, version, longer)
        else:
            send(identifier, error={'code': -32601, 'message': 'Method not found'})
    service.closed.set()
    workers.shutdown()


if __name__ == '__main__':
    main()
