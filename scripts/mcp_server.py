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
from runner.dispatch import list_threads, state_dir
from runner.plugin_config import load_config, redact
from runner.store import TERMINAL, plain_directory
from runner.task_state import ACTIONS, FIELDS, Tasks

VERSIONS = ('2024-11-05', '2025-03-26', '2025-06-18', '2025-11-25')
LINE_LIMIT = 1024 * 1024
STRING = {'type': 'string', 'minLength': 1}
BOOL = {'type': 'boolean'}
STRINGS = {'type': 'array', 'items': STRING}


def integer(minimum, maximum):
    return {'type': 'integer', 'minimum': minimum, 'maximum': maximum}


def choice(values):
    return {**STRING, 'enum': list(values)}


RUN_FIELDS = {
    'workdir': STRING, 'task': STRING, 'sandbox': choice(('workspace-write', 'read-only')),
    'effort': choice(cli.EFFORT_BUDGET), 'model': STRING, 'resume': STRING, 'lane': STRING,
    'task_id': STRING, 'timeout': integer(1, 3600), 'add_dirs': STRINGS,
    'checks': {'type': 'array', 'items': STRINGS}, 'required_files': STRINGS,
    'backend': choice(('cli', 'sdk')),
}
RUN_PATH = {'run_dir': STRING}


def definition(name, description, properties, required=(), readonly=False):
    return {'name': name, 'description': description,
            'inputSchema': {'type': 'object', 'properties': properties,
                            'required': list(required), 'additionalProperties': False},
            'annotations': {'readOnlyHint': readonly, 'openWorldHint': False}}


TOOLS = {tool['name']: tool for tool in (
    definition('codex_run', '同步执行 Codex 任务，返回验收回执。', RUN_FIELDS, ('workdir', 'task')),
    definition('codex_start', '后台派发 Codex 任务，返回接单回执。', RUN_FIELDS, ('workdir', 'task')),
    definition('codex_wait', '有界等待。超时后原任务继续运行。', {**RUN_PATH, 'timeout': integer(0, 300)}, RUN_PATH, True),
    definition('codex_status', '查询运行状态和进度。', RUN_PATH, RUN_PATH, True),
    definition('codex_cancel', '请求取消指定运行并保留进度。', RUN_PATH, RUN_PATH),
    definition('codex_list_threads', '列出已登记的 Codex 线程。', {'workdir': STRING, 'limit': integer(1, 1000)}, readonly=True),
    definition('codex_doctor', '检查插件、配置和本地 Codex CLI。', {'refresh': BOOL}, readonly=True),
    definition('codex_task_state', '显式管理会话的持续执行状态。',
               {'action': choice(sorted(ACTIONS)), 'conversation_id': STRING, 'goal': STRING,
                **dict.fromkeys(FIELDS, STRINGS), 'max_continuations': integer(0, 10000)},
               ('action', 'conversation_id')),
    definition('codex_config', '只读查询生效配置。', {}, readonly=True),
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
        if not isinstance(value, str) or not value.strip() or '\0' in value or (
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
            return {'threads': list_threads(shared, workdir, fields.get('limit', 20))}
        if name in {'codex_run', 'codex_start'}:
            return self.submit(name, fields, defaults, shared)
        run = shared_run(fields['run_dir'], shared)
        if name == 'codex_wait':
            return cli.wait_result(run, fields.get('timeout', 60), stop_wait=self.closed)
        if name == 'codex_cancel':
            return cli.cancel_run(run)
        result = cli.read_result(run)
        return {key: result[key] for key in ('status','exit_code','run_id','run_dir','thread_id',
                                              'duration_s','progress','pending_reconciliation') if key in result}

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
        run, accepted = cli.submit(request, prompt, schema, reap_background=True)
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
        wrapped = {'content': [{'type': 'text', 'text': json.dumps(result, ensure_ascii=False)}],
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
            send(identifier, result={'protocolVersion': version, 'capabilities': {'tools': {}},
                                     'serverInfo': {'name': 'codex-subagent', 'version': VERSION}})
        elif method == 'ping':
            send(identifier, result={})
        elif method == 'tools/list':
            send(identifier, result={'tools': list(TOOLS.values())})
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
