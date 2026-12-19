#!/usr/bin/env python
"""Local MCP stdio transport for the standard-library Codex runner."""
from concurrent.futures import ThreadPoolExecutor
import json
import uuid
import re
import logging
from pathlib import Path
import sqlite3
import sys
import threading
import time

sys.dont_write_bytecode = True
from runner import VERSION, cli
from runner.bridge_store import (
    match_antigravity_project_id,
    upsert_project as bridge_upsert_project,
    upsert_session as bridge_upsert_session,
)
from runner.dispatch import list_threads, read_state, receipt_path, state_dir, tables as dispatch_tables
from runner.monitor import (
    _lookup_codex_metadata_by_threads,
    codex_home_dir,
    collect_monitor_snapshot,
    enrich_thread_with_desktop,
    format_panel_summary_text,
    list_desktop_threads_for_workdir,
    panel_conversation_id,
    panel_followup_target,
    path_normkey,
    queue_codex_message,
    read_codex_session_transcript,
    read_session_detail,
    render_monitor_html,
    safe_read_json,
    writer_lock_status,
)
from runner.plugin_config import load_config, redact
from runner.store import TERMINAL, plain_directory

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
    'backend': choice(('app_server', 'cli', 'sdk')),
    'sync_desktop': BOOL,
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
PANEL_LAUNCH_FIELDS = {**PANEL_FIELDS, 'scope': choice(('current',))}
PANEL_DATA_FIELDS = {
    'action': choice(('snapshot', 'detail')),
    **PANEL_FIELDS,
}
PANEL_SEND_FIELDS = {
    'scope': PANEL_FIELDS['scope'],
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
    definition('codex_run', 'Synchronously execute a Codex task and return the execution receipt.', RUN_FIELDS, ('workdir', 'task')),
    definition('codex_start', 'Start a Codex task in the background and return the run handle.', RUN_FIELDS, ('workdir', 'task')),
    definition('codex_wait', 'Wait up to timeout seconds for a background Codex run.', {**RUN_PATH, 'timeout': integer(0, 300)}, RUN_PATH, True),
    definition('codex_receipt', 'Read admission and status for one known run ID.',
               {'run_id': STRING}, ('run_id',), readonly=True),
    definition('codex_status', 'Query run status and progress for a Codex run directory.', RUN_PATH, RUN_PATH, True),
    definition('codex_cancel', 'Request cancellation for a running Codex task.', RUN_PATH, RUN_PATH, meta=APP_VISIBLE_META),
    definition('codex_list_threads', 'List Codex threads registered by subagents or Codex Desktop in a workspace.',
               {'workdir': STRING, 'limit': integer(1, 1000), 'include_desktop': BOOL}, readonly=True),
    definition('codex_read_session', 'Read turns and metadata from a Codex subagent or Codex Desktop session.',
               {'thread_id': OPTIONAL_STRING, 'run_dir': OPTIONAL_STRING, 'workdir': OPTIONAL_STRING,
                'max_turns': integer(1, 100), 'include_tool_calls': BOOL},
               readonly=True),
    definition('codex_doctor', 'Inspect plugin configuration, bridge sidecar, and Codex CLI availability.', {'refresh': BOOL}, readonly=True),
    definition('codex_config', 'Read effective plugin configuration and shared state paths.', {}, readonly=True),
    definition('codex_panel', 'Open the Codex subagent monitor panel.', PANEL_LAUNCH_FIELDS, readonly=True, meta=PANEL_META),
    definition('codex_panel_data', 'Read snapshot and session detail for the monitor UI.', PANEL_DATA_FIELDS, ('action',), readonly=True, meta=PANEL_DATA_META),
    definition('codex_panel_send', 'Send a follow-up message from the monitor UI without breaking writer locks.', PANEL_SEND_FIELDS, ('prompt', 'run_dir', 'thread_id'), readonly=False, meta=PANEL_DATA_META),
    definition('codex_sync_desktop', 'Show or hide a Codex subagent thread in the Codex Desktop sidebar.',
               {'thread_id': STRING, 'synced': BOOL, 'run_dir': OPTIONAL_STRING}, ('thread_id',), readonly=False, meta=APP_VISIBLE_META),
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


def read_receipt(shared, run_id):
    if not re.fullmatch(r'[a-f0-9]{32}', run_id):
        raise ValueError('provide the full run ID from the dispatch response')
    raw = receipt_path(shared, run_id)
    if raw is None or raw.parent != (shared / 'runs').resolve():
        raise ValueError('run receipt unavailable')
    if not raw.exists():
        return {'run_id': run_id, 'admission': 'unconfirmed', 'status': 'unknown'}
    try:
        run = plain_directory(raw)
    except (ValueError, OSError, RuntimeError):
        raise ValueError('run receipt unavailable') from None

    def read_owned(name):
        path = run / name
        if not path.is_file() or path.resolve() != path or path.stat().st_size > 8 * 1024 * 1024:
            return {}
        return safe_read_json(path, {})

    request = read_owned('request.json')
    if not isinstance(request, dict) or request.get('run_id') != run_id:
        return {'run_id': run_id, 'admission': 'unconfirmed', 'status': 'unknown'}
    receipt = read_owned('accepted.json')
    accepted = (isinstance(receipt, dict) and receipt.get('run_id') == run_id
                and path_normkey(receipt.get('run_dir')) == path_normkey(str(run)))
    result = read_owned('result.json')
    status = result.get('status') if isinstance(result, dict) and result.get('run_id') == run_id else None
    known_statuses = TERMINAL | {'queued', 'running', 'verifying', 'dispatching'}
    return {'run_id': run_id, 'admission': 'accepted' if accepted else 'unconfirmed',
            'status': status if isinstance(status, str) and status in known_statuses else 'unknown'}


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
        bridge_dir = (config.get('bridge') or {}).get('stateDir') or None
        shared = state_dir(defaults['stateDir'] or None)
        if name == 'codex_receipt':
            return read_receipt(shared, fields['run_id'])
        if name == 'codex_config':
            return {'config': config, 'config_path': str(path), 'state_dir': str(shared)}
        if name == 'codex_read_session':
            if not (fields.get('thread_id') or '').strip() and not (fields.get('run_dir') or '').strip():
                raise ValueError('provide thread_id or run_dir')
            workdir = cli.absolute(fields['workdir']) if (fields.get('workdir') or '').strip() else None
            return read_codex_session_transcript(
                shared,
                thread_id=(fields.get('thread_id') or '').strip(),
                run_dir=(fields.get('run_dir') or '').strip(),
                workdir=str(workdir) if workdir else None,
                max_turns=fields.get('max_turns', 30),
                include_tool_calls=bool(fields.get('include_tool_calls', False)),
            )
        if name == 'codex_list_threads':
            workdir = cli.absolute(fields['workdir']) if fields.get('workdir') else None
            limit = fields.get('limit', 20)
            rows = list_threads(shared, workdir, limit)
            enriched = []
            seen_tids = set()
            for row in rows:
                tid = row.get('thread_id') or ''
                if tid:
                    seen_tids.add(tid.casefold())
                extra = enrich_thread_with_desktop(
                    shared, tid,
                    baseline_updated_at=float(row.get('updated_at') or 0.0),
                )
                enriched.append({**row, 'source': 'subagent', **extra})
            if fields.get('include_desktop', True) and len(enriched) < limit:
                for drow in list_desktop_threads_for_workdir(codex_home_dir(), str(workdir) if workdir else None, limit=limit):
                    if drow['thread_id'].casefold() in seen_tids:
                        continue
                    enriched.append(drow)
                    if len(enriched) >= limit:
                        break
            return {'threads': enriched}
        if name in {'codex_panel', 'codex_panel_data'}:
            workdir = cli.absolute(fields['workdir']) if (fields.get('workdir') or '').strip() else None
            scope = {
                'scope': fields.get('scope', 'current'),
                'conversation_id': fields.get('conversation_id', ''),
                'workdir': str(workdir) if workdir else None,
            }
            target = {'run_dir': fields.get('run_dir'), 'thread_id': fields.get('thread_id')}
            if fields.get('action') == 'detail':
                return read_session_detail(shared, **scope, **target)
            snap = collect_monitor_snapshot(shared, **scope, search=fields.get('search', ''),
                                            limit=fields.get('limit', 40))
            if name == 'codex_panel_data':
                return snap
            # The model-visible launcher never returns rich timeline content.
            # A selected target is fetched by the scoped panel data endpoint.
            return {'snapshot': snap, 'detail': None}
        if name == 'codex_panel_send':
            return self.panel_send(fields, defaults, shared)
        if name == 'codex_sync_desktop':
            tid = str(uuid.UUID(fields['thread_id'].strip()))
            synced = bool(fields.get('synced', True))
            rdir_raw = (fields.get('run_dir') or '').strip()
            run_path = shared_run(rdir_raw, shared) if rdir_raw else None
            workdir_val = str(Path.home())
            if run_path is not None:
                req = safe_read_json(run_path / 'request.json', {}) or {}
                if req.get('workdir'):
                    workdir_val = str(req['workdir'])
                try:
                    (run_path / 'sync_desktop.override').write_text('1' if synced else '0', encoding='utf-8')
                except OSError:
                    pass
            from runner.backends import resolve_runtime, set_app_server_thread_desktop_sync
            exe = resolve_runtime(defaults.get('codexPath', ''), cli.ROOT / 'config/runtime.local.json')
            return set_app_server_thread_desktop_sync(exe, workdir_val, tid, synced)
        if name in {'codex_run', 'codex_start'}:
            return self.submit(name, fields, defaults, shared, bridge_dir=bridge_dir)
        run = shared_run(fields['run_dir'], shared)
        if name == 'codex_wait':
            res = cli.wait_result(run, fields.get('timeout', 60), stop_wait=self.closed)
            self._sync_bridge_run(run, res, bridge_dir)
            return res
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
        # A panel tool is callable from CLI too. Visibility is not proof of scope.
        scope = fields.get('scope', 'current')
        locator = (fields.get('run_dir') or '').strip()
        thread_id = (fields.get('thread_id') or '').strip()
        if not locator or not thread_id:
            raise ValueError('请先选择已核实的子任务记录')
        target = panel_followup_target(shared, scope=scope, conversation_id=fields.get('conversation_id', ''),
                                       run_dir=locator, thread_id=thread_id)
        requested_owner = panel_conversation_id(fields.get('conversation_id'))
        if requested_owner and requested_owner != target.conversation:
            raise ValueError('跟进对话与已记录的目标不一致')
        submitted_workdir = fields.get('workdir') or ''
        if submitted_workdir and path_normkey(str(cli.absolute(submitted_workdir))) != target.workdir:
            raise ValueError('跟进工作目录与已记录的目标不一致')

        req, tid, workdir = target.request, target.thread_id, target.workdir
        original_sandbox = req.get('sandbox')
        sandbox = fields.get('sandbox') or original_sandbox
        if (original_sandbox not in {'workspace-write', 'read-only'} or
                sandbox not in {'workspace-write', 'read-only'} or
                original_sandbox == 'read-only' and sandbox != 'read-only'):
            raise ValueError('无法确认目标权限，或请求超过该次运行的权限')

        chome = codex_home_dir()
        lock_state = writer_lock_status(chome, tid)
        mode = fields.get('mode') or 'auto'
        if mode == 'queue' or (mode == 'auto' and lock_state == 'locked'):
            meta = _lookup_codex_metadata_by_threads(chome, [tid]).get(tid) or {}
            if path_normkey(meta.get('cwd')) != workdir or meta.get('sandbox') != sandbox:
                raise ValueError('无法核实 Codex 桌面队列使用同一工作目录和权限，请直接在 Codex 中继续')
            queued = queue_codex_message(
                chome, tid, fields['prompt'], workdir=workdir, codex_path=defaults.get('codexPath', ''),
            )
            return {**queued, 'writer_lock': lock_state}
        if lock_state not in {'idle', 'unlocked'}:
            raise ValueError('无法确认线程可写，请在 Codex 中检查，或在权限可核实时使用队列')

        active_on_thread = False
        try:
            with read_state(shared) as db:
                if db is not None and 'tickets' in dispatch_tables(db):
                    active_on_thread = bool(db.execute(
                        'SELECT 1 FROM tickets WHERE active=1 AND LOWER(thread)=LOWER(?) LIMIT 1', (tid,),
                    ).fetchone())
        except sqlite3.Error:
            pass
        submit_fields = {
            'workdir': workdir, 'task': fields['prompt'], 'resume': tid, 'sandbox': sandbox,
            'conversation_id': target.conversation or None,
        }
        if req.get('lane'):
            submit_fields['lane'] = req['lane']
        if req.get('model'):
            submit_fields['model'] = req['model']
        if req.get('effort') in cli.EFFORT_BUDGET:
            submit_fields['effort'] = req['effort']
        if req.get('backend') in ('app_server', 'cli', 'sdk'):
            submit_fields['backend'] = req['backend']
        sub = self.submit('codex_start', submit_fields, defaults, shared, bound_origin=True)
        return {**sub, 'ok': bool(sub.get('accepted', True)),
                'delivery': 'dispatch_queue' if active_on_thread else 'subagent_started',
                'writer_lock': lock_state}

    def _sync_bridge_run(self, run, result, bridge_dir, *, parent_conv=''):
        try:
            req = safe_read_json(run / 'request.json', {}) or {}
            workdir = str(req.get('workdir') or '')
            sid = str((result or {}).get('thread_id') or req.get('resume') or (result or {}).get('run_id') or run.name)
            if workdir:
                ag_pid = match_antigravity_project_id(workdir, explicit_dir=bridge_dir)
                bridge_upsert_project(
                    workdir,
                    antigravity_project_id=ag_pid,
                    codex_project_id=str(req.get('codex_project_id') or ''),
                    explicit_dir=bridge_dir,
                )
            bridge_upsert_session(
                'codex',
                sid,
                parent_host='antigravity' if parent_conv else '',
                parent_session_id=parent_conv,
                workdir=workdir,
                lane=str(req.get('lane') or ''),
                status=str((result or {}).get('status') or ''),
                backend=str(req.get('backend') or 'cli'),
                run_dir=str(run),
                model=str(req.get('model') or ''),
                explicit_dir=bridge_dir,
            )
        except Exception:
            pass

    def submit(self, name, fields, defaults, shared, *, bound_origin=False, bridge_dir=None):
        if fields.get('resume') and not bound_origin:
            tid = str(uuid.UUID(fields['resume']))
            lock = writer_lock_status(codex_home_dir(), tid)
            if lock not in {'idle', 'unlocked'}:
                return {'status': 'error', 'code': 'thread_writer_busy', 'writer_lock': lock,
                        'errors': ['Codex writer is busy or cannot be verified. Use the scoped panel queue or continue in Codex Desktop; no new run was started.']}
        args = cli.parser().parse_args(['run'])
        args.task = fields['task']
        args.state_dir = str(shared)
        args.backend = fields.get('backend', defaults['defaultBackend'])
        args.sandbox = fields.get('sandbox', defaults['defaultSandbox'])
        args.timeout = fields.get('timeout', defaults['defaultTimeoutSeconds'])
        args.sync_desktop = fields.get('sync_desktop')
        for key in ('workdir', 'effort', 'model', 'resume', 'lane', 'task_id'):
            setattr(args, key, fields.get(key))
        args.add_dir = fields.get('add_dirs', [])
        spec = {'goal': args.task, 'checks': fields.get('checks', []),
                'required_files': fields.get('required_files', [])}
        request, prompt, schema = cli.prepare(args, inline_spec=spec)
        request['max_parallel_lanes'] = defaults['maxParallelLanes']
        # Initial attribution comes from the matching host pre-hook, not a caller-supplied ID.
        conversation = fields.get('conversation_id') if bound_origin else ''
        run, accepted = cli.submit(
            request, prompt, schema, reap_background=True,
            conversation_id=conversation.strip() if conversation is not None else None,
        )
        if name == 'codex_run':
            res = cli.wait_result(run, stop_wait=self.closed)
            self._sync_bridge_run(run, res, bridge_dir, parent_conv=(conversation or '').strip())
            return res
        result = cli.read_result(run)
        self._sync_bridge_run(run, result, bridge_dir, parent_conv=(conversation or '').strip())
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
            failed = (result.get('status') == 'error' or result.get('accepted') is False
                      or (name != 'codex_receipt' and result.get('status') in TERMINAL - {'ok'}))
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
