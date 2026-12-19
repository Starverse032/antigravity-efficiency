from __future__ import annotations

import json
import hashlib
import os
from pathlib import Path
import queue
import re
import shutil
import signal
import subprocess
import sys
import threading
import time

from .store import read_json, write_json
from . import VERSION

def store_executables():
    if os.name != 'nt':
        return []
    shell = Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
    script = ('[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false); '
              'Get-AppxPackage -Name OpenAI.Codex | Sort-Object Version -Descending | '
              'ForEach-Object { $_.InstallLocation }')
    try:
        result = subprocess.run([str(shell), '-NoProfile', '-NonInteractive', '-Command', script],
                                stdin=subprocess.DEVNULL, capture_output=True, timeout=5,
                                creationflags=subprocess.CREATE_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired):
        return []
    roots = result.stdout.decode('utf-8', 'replace').splitlines() if result.returncode == 0 else []
    return [Path(root.strip()) / 'app/resources/codex.exe' for root in roots if root.strip()]


def find_codex(explicit='') -> Path:
    explicit = explicit or os.environ.get('CODEX_SUBAGENT_CODEX', '')
    if explicit:
        path = Path(os.path.expandvars(explicit)).expanduser().resolve()
        if not path.is_file() or not os.access(path, os.X_OK):
            raise ValueError(f'Codex executable does not exist or is not executable: {path}. '
                             'Correct the fixed path or select automatic discovery with '
                             'python scripts/setup_runtime.py --local-cli')
        if os.name=='nt' and path.suffix.lower() not in {'.exe','.com'}:
            raise ValueError('pass the native codex.exe, not a batch or PowerShell shim')
        return path
    path_name = shutil.which('codex')
    candidates = []
    if path_name:
        path = Path(path_name).resolve()
        if os.name == 'nt' and path.suffix.lower() not in {'.exe', '.com'}:
            candidates.extend(path.parent.glob('node_modules/@openai/codex*/**/codex.exe'))
        else:
            candidates.append(path)
    if os.name == 'nt':
        candidates.extend(store_executables())
        local = os.environ.get('LOCALAPPDATA')
        if not local:
            try:
                local = str(Path.home() / 'AppData/Local')
            except RuntimeError:
                # A host sandbox may omit the profile environment variables.
                local = ''
        if local:
            root = Path(local) / 'OpenAI/Codex/bin'
            candidates.append(root / 'codex.exe')
            candidates.extend(sorted(root.glob('*/codex.exe'), key=lambda p: p.stat().st_mtime, reverse=True))
    for path in candidates:
        try:
            if path.is_file() and os.access(path, os.X_OK):
                return path.resolve()
        except OSError:
            continue
    raise ValueError('Codex CLI not found; install it, expose it to this host or pass --codex-path')


def resolve_runtime(explicit, config_path) -> Path:
    if explicit:
        return find_codex(explicit)
    local = read_json(config_path, {})
    if not isinstance(local, dict):
        raise ValueError(f'invalid runtime configuration: {config_path}')
    path = local.get('codex_path', '')
    mode = local.get('mode')
    legacy_store = mode == 'existing-cli' and re.search(r'(?:^|[/\\])WindowsApps[/\\]OpenAI\.Codex_', path, re.I)
    if mode == 'fixed' and not path:
        raise ValueError(f'fixed runtime requires codex_path in {config_path}')
    return find_codex('' if mode == 'auto' or legacy_store else path)


def probe_codex(executable, cwd=None) -> str:
    try:
        result = subprocess.run([str(executable), '--version'], cwd=cwd, stdin=subprocess.DEVNULL,
                                capture_output=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(f'cannot execute Codex CLI at {executable}: {exc}. Check host permissions or configure --codex-path.') from exc
    if result.returncode != 0:
        detail = result.stderr.decode('utf-8', 'replace').strip()[:500]
        raise ValueError(f'Codex CLI probe failed at {executable} (exit {result.returncode}): {detail}')
    return result.stdout.decode('utf-8', 'replace').strip()

def cli_command(req: dict, prompt='-') -> list[str]:
    exe = find_codex(req.get('codex_path', ''))
    resume = req.get('resume')
    cmd = [str(exe), 'exec'] + (['resume', resume] if resume else [])
    if not req.get('require_git_repo'):
        cmd += ['--skip-git-repo-check']
    if req['approval'] == 'approve-for-me':
        if resume:
            # Global options belong before exec, including in resume mode.
            cmd = [str(exe), '--approve-for-me', *cmd[1:]]
        else:
            cmd += ['--approve-for-me']
    else:
        cmd += ['-c', f'approval_policy="{req["approval"]}"']
        cmd += (['-c', f'sandbox_mode="{req["sandbox"]}"'] if resume
                else ['-s', req['sandbox']])
    if not resume:
        cmd += ['-C', req['workdir']]
    if req.get('danger'):
        cmd += ['--dangerously-bypass-approvals-and-sandbox']
    if req.get('model'):
        cmd += ['-m', req['model']]
    if req.get('effort'):
        cmd += ['-c', f'model_reasoning_effort="{req["effort"]}"']
    for item in req.get('config', []):
        cmd += ['-c', item]
    roots = list(req.get('add_dirs', []))
    if req.get('structured_output') and req['sandbox'] == 'workspace-write':
        roots.append(req['run_dir'])
    roots = list(dict.fromkeys(roots))
    if roots and resume and req['sandbox'] == 'workspace-write':
        cmd += ['-c', 'sandbox_workspace_write.writable_roots='+json.dumps(roots, ensure_ascii=False)]
    elif roots and not resume and req['sandbox'] == 'workspace-write':
        for path in roots:
            cmd += ['--add-dir', path]
    for path in req.get('input_images', []):
        cmd += ['-i', path]
    if req.get('ephemeral'):
        cmd += ['--ephemeral']
    if req.get('structured_output'):
        cmd += ['--output-schema', str(Path(req['run_dir'])/'response-schema.json')]
    cmd += ['--json', '-o', str(Path(req['run_dir'])/'last-message.md'), '--', prompt]
    return cmd

def empty_execution():
    return {'status': 'failed', 'thread_id': '', 'turn_id': '', 'final_message': '',
            'final_message_source': '', 'usage': {}, 'tool_calls': [],
            'generation_sources': [], 'generation_evidence': [], 'warnings': [], 'errors': [],
            'codex_returncode': None, 'changed_files': [], 'last_event_at': None,
            'completed_tool_count': 0}

def progress(run, state, phase, detail='', *, event=False):
    if event:
        state['last_event_at'] = time.time()
    try:
        write_json(run/'progress.json', {'thread_id':state['thread_id'], 'turn_id':state['turn_id'],
                   'phase':phase, 'detail':detail[:80], 'recent_action':detail[:80],
                   'completed_tool_count':state.get('completed_tool_count', 0),
                   'last_event_at':state.get('last_event_at'), 'updated_at':time.time()}, attempts=1)
    except OSError as exc:
        warning=f'could not publish optional progress snapshot: {exc}'
        if warning not in state['warnings']: state['warnings'].append(warning)

def norm(value):
    return re.sub('[^a-z0-9]', '', str(value).lower())

def consume_item(item: dict, state: dict):
    kind = norm(item.get('type', ''))
    if kind in {'agentmessage', 'assistantmessage'}:
        text = item.get('text', '')
        phase = item.get('phase')
        if text and (phase in {None, 'final_answer'}):
            state['final_message'] = text
            state['final_message_source'] = 'events'
    elif kind in {'imagegeneration', 'imagegenerationcall'}:
        state['completed_tool_count'] += 1
        path = item.get('savedPath') or item.get('saved_path')
        if path and item.get('status') in {'completed', 'succeeded', 'success'} and not item.get('failure'):
            state['generation_sources'].append(str(path))
            try:
                sha=hashlib.sha256()
                with Path(path).open('rb') as source:
                    for block in iter(lambda:source.read(1024*1024),b''): sha.update(block)
                state['generation_evidence'].append({'path':str(path),'sha256':sha.hexdigest()})
            except OSError as exc:
                state['warnings'].append(f'could not snapshot completed generation output: {exc}')
    else:
        known = {'commandexecution', 'mcptoolcall', 'functioncall', 'customtoolcall',
                 'filechange', 'websearch', 'localtoolcall'}
        if kind in known:
            state['completed_tool_count'] += 1
            state['tool_calls'].append({
                'name': kind, 'label': str(item.get('command') or item.get('tool') or kind)[:4000],
                'exit': item.get('exitCode', item.get('exit_code')), 'status': item.get('status'),
                'output_head': str(item.get('aggregatedOutput') or item.get('aggregated_output') or '')[:2000]})
    if kind == 'filechange' and item.get('status') not in {'failed', 'in_progress'}:
        for change in item.get('changes') or ():
            if isinstance(change, dict) and isinstance(change.get('path'), str):
                if change['path'] not in state['changed_files']:
                    state['changed_files'].append(change['path'])

def save_progress(run, state, phase, action='', *, event=True):
    progress(run, state, phase, action, event=event)
    try:
        write_json(run/'backend-progress.json', state, attempts=1)
    except OSError:
        pass  # The event journal and the final result remain independent of progress snapshots.


def writer_busy(message, thread_id):
    if not thread_id:
        return False
    text = str(message).casefold()
    return bool(re.search(r'\bthread\s+[`\'\"]?'+re.escape(thread_id.casefold())+
                          r'[`\'\"]?\s+already has an active writer\b', text))


def busy_result(state, thread_id):
    state.update(status='thread_busy', thread_id=thread_id,
                 errors=[f'Thread {thread_id} already has an active writer. '
                         'Release the writing client before retrying the resume.'])
    return state


def soft_interrupt(proc):
    if proc.poll() is not None:
        return False
    if os.name != 'nt':
        proc.send_signal(signal.SIGINT)
        return True
    # Each CLI process has a hidden private console. Signal only that console;
    # the supervisor still owns and can terminate the entire job if needed.
    import ctypes
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.FreeConsole()
    if not kernel.AttachConsole(proc.pid):
        return False
    try:
        if not kernel.SetConsoleCtrlHandler(None, True):
            return False
        return bool(kernel.GenerateConsoleCtrlEvent(0, 0))
    finally:
        kernel.FreeConsole()


def cli_attempt(req, run, command, prompt):
    state = empty_execution()
    stop_watcher = threading.Event()
    launch = {}
    if os.name == 'nt':
        info = subprocess.STARTUPINFO()
        info.dwFlags = subprocess.STARTF_USESHOWWINDOW
        info.wShowWindow = subprocess.SW_HIDE
        launch.update(startupinfo=info, creationflags=subprocess.CREATE_NEW_CONSOLE)
        command = [sys.executable, '-B', str(Path(__file__).with_name('processes.py')), '_console_cli', *command]
    with (run/'cli-stderr.log').open('wb') as err, (run/'events.jsonl').open('a', encoding='utf-8') as events:
        proc = subprocess.Popen(command, cwd=req['workdir'], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=err, **launch)
        def send():
            try:
                proc.stdin.write(prompt.encode('utf-8') if prompt is not None else (run/'prompt.md').read_bytes())
                proc.stdin.close()
            except (BrokenPipeError, OSError):
                pass

        def watch():
            while not stop_watcher.wait(.1):
                if (run/'cancel.request').exists():
                    try:
                        signaled = soft_interrupt(proc)
                    except OSError:
                        signaled = False
                    status = 'sent' if signaled else 'unavailable'
                    try:
                        (run/'cli-soft-interrupt').write_text(status, encoding='utf-8')
                    except OSError:
                        pass
                    return

        sender = threading.Thread(target=send, daemon=True)
        watcher = threading.Thread(target=watch, daemon=True)
        sender.start()
        watcher.start()
        terminal = None
        failed_turn = False
        turn_observed = False
        last_publish = 0
        recent_action = ''
        try:
            for raw in proc.stdout:
                line = raw.decode('utf-8', 'replace')
                events.write(line)
                events.flush()
                try:
                    event = json.loads(line)
                    if not isinstance(event, dict):
                        continue
                except ValueError:
                    continue
                kind = norm(event.get('type', ''))
                action = kind if kind in {'threadstarted', 'turnstarted', 'turncompleted', 'turnfailed'} else ''
                if kind == 'threadstarted':
                    state['thread_id'] = event.get('thread_id', '')
                elif kind == 'turnstarted':
                    turn_observed = True
                    state['turn_id'] = event.get('turn_id', '')
                elif kind == 'itemcompleted' and isinstance(event.get('item'), dict):
                    turn_observed = True
                    consume_item(event['item'], state)
                    action = event['item'].get('type', '')
                    action = action if action in {'command_execution', 'file_change', 'mcp_tool_call',
                                                  'web_search', 'agent_message', 'image_generation',
                                                  'reasoning', 'todo_list'} else 'item_completed'
                elif kind.startswith('item'):
                    turn_observed = True
                elif kind == 'turncompleted':
                    terminal = 'completed'
                    turn_observed = True
                    state['usage'] = event.get('usage', {})
                elif kind in {'error', 'turnfailed'}:
                    if kind == 'turnfailed':
                        failed_turn = True
                        terminal = 'failed'
                    state['errors'].append(str(event.get('error') or event.get('message') or event))
                state['turn_observed'] = turn_observed
                state['turn_terminal'] = 'failed' if failed_turn else terminal
                if action or kind == 'error':
                    recent_action = action or 'error'
                    save_progress(run, state, 'running', recent_action)
                    last_publish = time.monotonic()
                else:
                    state['last_event_at'] = time.time()
                    if time.monotonic() - last_publish >= 1:
                        progress(run, state, 'running', recent_action)
                        last_publish = time.monotonic()
            state['codex_returncode'] = proc.wait()
        finally:
            stop_watcher.set()
            watcher.join(timeout=.2)
            sender.join(timeout=.2)
            if hasattr(proc.stdout, 'close'):
                proc.stdout.close()
    last = run/'last-message.md'
    last_message = last.read_text('utf-8').strip() if last.is_file() else ''
    if last_message:
        state['final_message'] = last_message
        state['final_message_source'] = 'output_last_message'
    state['thread_id'] = state['thread_id'] or req.get('resume', '')
    if state['codex_returncode'] == 0 and terminal == 'completed' and not failed_turn and state['final_message']:
        state['status'] = 'completed'
    elif state['codex_returncode'] != 0 and not turn_observed and not state['final_message']:
        with (run/'cli-stderr.log').open('rb') as err:
            err.seek(max(0, (run/'cli-stderr.log').stat().st_size - 65536))
            stderr = err.read().decode('utf-8', 'replace')
        if writer_busy('\n'.join([stderr, *state['errors']]), req.get('resume')):
            return busy_result(state, req['resume'])
        state['errors'].append(f'CLI exited before an observable turn (rc={state["codex_returncode"]}); see cli-stderr.log')
    else:
        state['errors'].append(f'CLI did not complete a turn with a final response (rc={state["codex_returncode"]}, terminal={terminal})')
    return state


def cli_backend(req: dict, run: Path, *, schema=None, prompt=None) -> dict:
    if schema is not None:
        write_json(run/'response-schema.json', schema)
    command = cli_command({**req, 'structured_output': schema is not None or req.get('structured_output')})
    write_json(run/'command.json', command[:-1] + ['<prompt supplied through stdin>'])
    started = time.monotonic()
    state = cli_attempt(req, run, command, prompt)
    delay = .25
    while state['status'] == 'thread_busy' and not (run/'cancel.request').exists():
        if time.monotonic() - started + delay >= 5:
            break
        save_progress(run, state, 'waiting_for_writer', 'thread_busy', event=False)
        time.sleep(delay)
        if (run/'cancel.request').exists():
            break
        state = cli_attempt(req, run, command, prompt)
        delay = min(1, delay * 2)
    return state

def inspect_sdk_turn(executable, workdir, thread_id, turn_id):
    """Query one recorded turn via the SDK without resuming or starting a turn."""
    from openai_codex.client import CodexClient, CodexConfig
    config = CodexConfig(codex_bin=str(executable), cwd=str(workdir), config_overrides=(),
                         client_name='codex_subagent', client_title='Codex Subagent', client_version=VERSION)
    client = CodexClient(config=config, approval_handler=lambda *_: {'decision': 'decline'})
    try:
        client.start()
        client.initialize()
        response = client.thread_read(thread_id, include_turns=True)
        thread = response.thread.model_dump(mode='json', by_alias=True, exclude_none=True)
        if not isinstance(thread, dict) or thread.get('id') != thread_id:
            return None
        matches = [turn for turn in thread.get('turns', [])
                   if isinstance(turn, dict) and turn.get('id') == turn_id]
        status = matches[0].get('status') if len(matches) == 1 else None
        return status if isinstance(status, str) else None
    finally:
        client.close()


def sdk_backend(req: dict, run: Path, *, schema=None, prompt=None) -> dict:
    from openai_codex.client import CodexClient, CodexConfig
    state = empty_execution()
    config = CodexConfig(codex_bin=req.get('codex_path') or None, cwd=req['workdir'],
                         config_overrides=tuple(req.get('config', [])),
                         client_name='codex_subagent', client_title='Codex Subagent', client_version=VERSION)
    # Never inherit the SDK client's permissive default approval handler.
    def deny_approval(method, params):
        state['warnings'].append(f'denied unexpected client approval request: {method}')
        return {'decision': 'decline'}
    client = CodexClient(config=config, approval_handler=deny_approval)
    done = threading.Event()
    ids = {}
    def interrupt_watcher():
        while not done.wait(.1):
            if (run/'cancel.request').exists() and ids.get('turn'):
                try:
                    client.turn_interrupt(ids['thread'], ids['turn'])
                except Exception:
                    pass
                return
    watcher = threading.Thread(target=interrupt_watcher, daemon=True)
    try:
        client.start()
        client.initialize()
        if req.get('project'):
            from .native_project import ensure_project, verify_membership
            state['codex_project_id'] = ensure_project(client, req)
        params = {'cwd': req['workdir'], 'sandbox': req['sandbox'],
                  'approvalPolicy': 'on-request' if req['approval'] == 'approve-for-me' else 'never'}
        if req['approval'] == 'approve-for-me':
            params['approvalsReviewer'] = 'auto_review'
        if req.get('model'):
            params['model'] = req['model']
        if req['sandbox'] == 'workspace-write':
            roots = list(req.get('add_dirs', []))
            if schema is not None:
                roots.append(req['run_dir'])
            if roots:
                params['config'] = {'sandbox_workspace_write.writable_roots': list(dict.fromkeys(roots))}
        if req.get('resume'):
            if sync_desktop:
                try:
                    client.request('thread/unarchive', {'threadId': req['resume']}, timeout=10)
                except Exception:
                    pass
            busy_deadline = time.monotonic() + 5
            delay = .25
            while True:
                try:
                    response = client.thread_resume(req['resume'], params)
                    break
                except Exception as exc:
                    if getattr(exc, 'code', None) != -32600 or not writer_busy(exc, req['resume']):
                        raise
                    if (run/'cancel.request').exists() or time.monotonic() + delay >= busy_deadline:
                        return busy_result(state, req['resume'])
                    state['thread_id'] = req['resume']
                    save_progress(run, state, 'waiting_for_writer', 'thread_busy', event=False)
                    time.sleep(delay)
                    delay = min(1, delay * 2)
        else:
            params['ephemeral'] = req.get('ephemeral', False)
            if state.get('codex_project_id'):
                params['projectId'] = state['codex_project_id']
            response = client.thread_start(params)
        state['thread_id'] = ids['thread'] = response.thread.id
        if state.get('codex_project_id'):
            verify_membership(client, response.thread, state['codex_project_id'], resume=bool(req.get('resume')))
        save_progress(run, state, 'starting_turn', event=False)
        input_items = [{'type':'text', 'text':prompt if prompt is not None else (run/'prompt.md').read_text('utf-8'), 'text_elements':[]}]
        input_items += [{'type':'localImage', 'path':path} for path in req.get('input_images', [])]
        turn_params = {'outputSchema': schema} if schema is not None else {}
        if req.get('effort'):
            turn_params['effort'] = req['effort']
        if (run/'cancel.request').exists():
            state['status'] = 'interrupted'
            return state
        state['turn_observed'] = True  # A disconnected start may already have reached the server.
        save_progress(run, state, 'starting_turn', event=False)
        started = client.turn_start(ids['thread'], input_items, turn_params)
        state['turn_id'] = ids['turn'] = started.turn.id
        save_progress(run, state, 'running', event=False)
        watcher.start()
        client.register_turn_notifications(ids['turn'])
        notifications = queue.Queue()

        def read_notifications():
            try:
                while not done.is_set():
                    event = client.next_turn_notification(ids['turn'])
                    notifications.put(('event', event))
                    if event.method == 'turn/completed':
                        return
            except Exception as exc:
                notifications.put(('reader_error', str(exc)))

        def inspect_turn():
            try:
                response = client.thread_read(ids['thread'], include_turns=True)
                thread = response.thread.model_dump(mode='json', by_alias=True, exclude_none=True)
                turn = next((item for item in thread.get('turns', []) if item.get('id') == ids['turn']), {})
                notifications.put(('query', turn))
            except Exception as exc:
                notifications.put(('query_error', str(exc)))

        threading.Thread(target=read_notifications, daemon=True).start()
        last_received = time.monotonic()
        next_query = last_received + 30
        querying = False
        with (run/'events.jsonl').open('w', encoding='utf-8') as events:
            while True:
                try:
                    kind, event = notifications.get(timeout=.25)
                except queue.Empty:
                    if not querying and time.monotonic() >= max(next_query, last_received + 30):
                        querying = True
                        threading.Thread(target=inspect_turn, daemon=True).start()
                    continue
                if kind == 'reader_error':
                    state['warnings'].append(f'SDK notification reader stopped: {event}')
                    last_received, next_query = time.monotonic() - 30, time.monotonic()
                    continue
                if kind.startswith('query'):
                    querying = False
                    next_query = time.monotonic() + 30
                    if kind == 'query_error':
                        warning = f'SDK turn status query failed: {event}'
                        if warning not in state['warnings']:
                            state['warnings'].append(warning)
                    elif event.get('status') in {'completed', 'interrupted', 'failed'}:
                        # Recover the final text without reapplying notifications already processed.
                        for item in event.get('items', []):
                            if norm(item.get('type')) in {'agentmessage', 'assistantmessage'}:
                                consume_item(item, state)
                        state['status'] = event['status']
                        state['turn_terminal'] = event['status']
                        if event.get('error'):
                            state['errors'].append(str(event['error']))
                        state['warnings'].append('SDK terminal turn recovered by thread/read after notification silence')
                        save_progress(run, state, 'running', 'turn_reconciled', event=False)
                        break
                    save_progress(run, state, 'running', 'turn_reconciling', event=False)
                    continue
                last_received = time.monotonic()
                payload = event.payload
                body = payload.model_dump(mode='json', by_alias=True, exclude_none=True) if hasattr(payload, 'model_dump') else getattr(payload, 'params', {})
                if event.method in {'item/started', 'item/completed'} and body.get('item', {}).get('type') == 'imageGeneration':
                    body['item'].pop('result', None)  # can be very large base64 data
                events.write(json.dumps({'method':event.method, 'params':body}, ensure_ascii=False)+'\n')
                events.flush()
                if event.method == 'item/completed' and isinstance(body.get('item'), dict):
                    consume_item(body['item'], state)
                    save_progress(run, state, 'running', 'item_completed')
                elif event.method == 'thread/tokenUsage/updated':
                    raw = body.get('tokenUsage', {}).get('last', {})
                    state['usage'] = {re.sub(r'(?<!^)(?=[A-Z])','_',k).lower():v for k,v in raw.items()}
                    save_progress(run, state, 'running', 'usage_updated')
                elif event.method == 'turn/completed':
                    turn = body['turn']
                    state['status'] = turn['status']
                    state['turn_terminal'] = turn['status']
                    if turn.get('error'):
                        state['errors'].append(str(turn['error']))
                    save_progress(run, state, 'running', 'turn_completed')
                    break
                else:
                    progress(run, state, 'running', 'notification', event=True)
        if state['status'] == 'completed' and not state['final_message']:
            state['status'] = 'failed'
            state['errors'].append('turn completed without a final response')
        (run/'last-message.md').write_text(state['final_message'], encoding='utf-8')
    finally:
        done.set()
        try:
            client.close()
        except OSError as exc:
            state['warnings'].append(f'could not close SDK transport cleanly: {exc}')
    return state

def app_server_command(req: dict) -> list[str]:
    exe = find_codex(req.get('codex_path', ''))
    cmd = [str(exe), 'app-server']
    for item in req.get('config', []):
        cmd += ['-c', item]
    cmd += ['--stdio']
    return cmd


def _derive_thread_title(prompt_text: str, lane: str = '') -> str:
    """Extract a clean one-line title for Codex Desktop sidebar display."""
    chosen = ''
    for raw_line in (prompt_text or '').splitlines():
        line = raw_line.strip().lstrip('#').strip()
        if not line or re.fullmatch(r'[-*_]{3,}', line):
            continue
        chosen = re.sub(r'\s+', ' ', line).strip()
        break
    if not chosen:
        return f'[{lane}]'[:80] if lane else ''
    if lane and not chosen.startswith(f'[{lane}]'):
        chosen = f'[{lane}] {chosen}'
    return chosen[:80]


class _AppServerError(RuntimeError):
    def __init__(self, code, message, data=None):
        super().__init__(message)
        self.code = code
        self.data = data


class _AppServerClient:
    """Minimal pure-stdlib JSON-RPC 2.0 client over `codex app-server --stdio`."""

    def __init__(self, command: list[str], cwd: str, stderr_path: Path | None = None, *, approval_handler=None):
        self.command = command
        self.cwd = cwd
        self.stderr_path = stderr_path
        self.approval_handler = approval_handler
        self.proc = None
        self._stderr_handle = None
        self._write_lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self._pending: dict[int, tuple[threading.Event, dict]] = {}
        self._next_id = 1
        self._reader_thread = None
        self._closed = False
        self.notifications: queue.Queue[tuple[str, dict | None]] = queue.Queue()

    def start(self) -> None:
        launch: dict = {}
        if os.name == 'nt':
            info = subprocess.STARTUPINFO()
            info.dwFlags = subprocess.STARTF_USESHOWWINDOW
            info.wShowWindow = subprocess.SW_HIDE
            launch.update(startupinfo=info, creationflags=subprocess.CREATE_NO_WINDOW)
        if self.stderr_path is not None:
            self._stderr_handle = self.stderr_path.open('ab')
            stderr_target = self._stderr_handle
        else:
            stderr_target = subprocess.DEVNULL
        self.proc = subprocess.Popen(
            self.command,
            cwd=self.cwd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=stderr_target,
            **launch,
        )
        self._reader_thread = threading.Thread(target=self._read_loop, daemon=True)
        self._reader_thread.start()

    def _send(self, payload: dict) -> None:
        proc = self.proc
        if proc is None or proc.stdin is None or self._closed:
            raise OSError('app-server transport is closed')
        encoded = (json.dumps(payload, ensure_ascii=False) + '\n').encode('utf-8')
        with self._write_lock:
            proc.stdin.write(encoded)
            proc.stdin.flush()

    def _read_loop(self) -> None:
        assert self.proc is not None and self.proc.stdout is not None
        approval_methods = {
            'item/commandExecution/requestApproval',
            'item/fileChange/requestApproval',
            'item/permissions/requestApproval',
            'execCommandApproval',
            'applyPatchApproval',
        }
        try:
            for raw in self.proc.stdout:
                line = raw.decode('utf-8', 'replace').strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue
                has_id = 'id' in msg
                method = msg.get('method')
                if has_id and not method:
                    req_id = msg['id']
                    with self._pending_lock:
                        entry = self._pending.pop(req_id, None)
                    if entry is not None:
                        ev, box = entry
                        box['msg'] = msg
                        ev.set()
                elif has_id and isinstance(method, str):
                    req_id = msg['id']
                    params = msg.get('params') or {}
                    if method in approval_methods and self.approval_handler is not None:
                        try:
                            decision = self.approval_handler(method, params)
                        except Exception:
                            decision = {'decision': 'decline'}
                        try:
                            self._send({'jsonrpc': '2.0', 'id': req_id, 'result': decision})
                        except OSError:
                            pass
                    else:
                        try:
                            self._send({
                                'jsonrpc': '2.0',
                                'id': req_id,
                                'error': {'code': -32601, 'message': f'Unsupported client request: {method}'},
                            })
                        except OSError:
                            pass
                elif isinstance(method, str):
                    self.notifications.put((method, msg.get('params') if isinstance(msg.get('params'), dict) else {}))
        finally:
            with self._pending_lock:
                pending = list(self._pending.values())
                self._pending.clear()
            for ev, box in pending:
                box['msg'] = {'error': {'code': -32000, 'message': 'app-server closed before responding'}}
                ev.set()
            self.notifications.put(('eof', None))

    def request(self, method: str, params: dict | None = None, *, timeout: float = 60.0) -> dict:
        with self._pending_lock:
            req_id = self._next_id
            self._next_id += 1
            ev = threading.Event()
            box: dict = {}
            self._pending[req_id] = (ev, box)
        payload: dict = {'jsonrpc': '2.0', 'id': req_id, 'method': method}
        if params is not None:
            payload['params'] = params
        try:
            self._send(payload)
        except BaseException:
            with self._pending_lock:
                self._pending.pop(req_id, None)
            raise
        if not ev.wait(timeout):
            with self._pending_lock:
                self._pending.pop(req_id, None)
            raise TimeoutError(f'app-server request timed out: {method}')
        msg = box.get('msg') or {}
        if 'error' in msg and msg['error'] is not None:
            err = msg['error']
            if isinstance(err, dict):
                raise _AppServerError(err.get('code'), str(err.get('message') or err), err.get('data'))
            raise _AppServerError(None, str(err))
        result = msg.get('result')
        return result if isinstance(result, dict) else {}

    def notify(self, method: str, params: dict | None = None) -> None:
        payload: dict = {'jsonrpc': '2.0', 'method': method}
        if params is not None:
            payload['params'] = params
        self._send(payload)

    def close(self) -> None:
        self._closed = True
        proc = self.proc
        if proc is not None:
            try:
                if proc.stdin and not proc.stdin.closed:
                    proc.stdin.close()
            except OSError:
                pass
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=3)
            if proc.stdout and not proc.stdout.closed:
                try:
                    proc.stdout.close()
                except OSError:
                    pass
        if self._reader_thread is not None:
            self._reader_thread.join(timeout=2)
        if self._stderr_handle is not None:
            try:
                self._stderr_handle.close()
            except OSError:
                pass


def inspect_app_server_turn(executable, workdir, thread_id, turn_id):
    """Query one recorded turn via pure-stdlib `codex app-server --stdio`."""
    client = _AppServerClient([str(executable), 'app-server', '--stdio'], str(workdir))
    try:
        client.start()
        client.request('initialize', {'clientInfo': {'name': 'antigravity-efficiency', 'title': 'Antigravity Efficiency', 'version': VERSION}})
        client.notify('initialized')
        response = client.request('thread/read', {'threadId': thread_id, 'includeTurns': True})
        thread = response.get('thread')
        if not isinstance(thread, dict) or thread.get('id') != thread_id:
            return None
        matches = [turn for turn in thread.get('turns', [])
                   if isinstance(turn, dict) and turn.get('id') == turn_id]
        status = matches[0].get('status') if len(matches) == 1 else None
        return status if isinstance(status, str) else None
    finally:
        client.close()


def set_app_server_thread_desktop_sync(executable, workdir, thread_id: str, synced: bool) -> dict:
    """Toggle Codex Desktop sidebar visibility using official thread/archive or thread/unarchive."""
    client = _AppServerClient([str(executable), 'app-server', '--stdio'], str(workdir))
    try:
        client.start()
        client.request('initialize', {
            'clientInfo': {
                'name': 'antigravity-efficiency',
                'title': 'Antigravity Efficiency',
                'version': VERSION,
            }
        })
        client.notify('initialized')
        method = 'thread/unarchive' if synced else 'thread/archive'
        client.request(method, {'threadId': thread_id}, timeout=15)
        return {
            'status': 'ok',
            'thread_id': thread_id,
            'desktop_synced': bool(synced),
            'archived': not bool(synced),
        }
    finally:
        client.close()


def app_server_backend(req: dict, run: Path, *, schema=None, prompt=None) -> dict:
    if schema is not None:
        write_json(run / 'response-schema.json', schema)
    command = app_server_command(req)
    write_json(run / 'command.json', [*command, '<stdio JSON-RPC 2.0>'])
    state = empty_execution()

    def deny_approval(method, params):
        state['warnings'].append(f'denied unexpected client approval request: {method}')
        return {'decision': 'decline'}

    client = _AppServerClient(command, req['workdir'], run / 'cli-stderr.log', approval_handler=deny_approval)
    done = threading.Event()
    ids: dict[str, str] = {}

    def interrupt_watcher():
        while not done.wait(.1):
            if (run / 'cancel.request').exists() and ids.get('turn') and ids.get('thread'):
                try:
                    client.request('turn/interrupt', {'threadId': ids['thread'], 'turnId': ids['turn']}, timeout=10)
                except Exception:
                    pass
                return

    watcher = threading.Thread(target=interrupt_watcher, daemon=True)
    prompt_text = prompt if prompt is not None else (run / 'prompt.md').read_text('utf-8')
    sync_desktop = bool(req.get('resume')) if req.get('sync_desktop') is None else bool(req.get('sync_desktop'))
    try:
        client.start()
        client.request('initialize', {
            'clientInfo': {
                'name': 'antigravity-efficiency',
                'title': 'Antigravity Efficiency',
                'version': VERSION,
            }
        })
        client.notify('initialized')

        sandbox = 'danger-full-access' if req.get('danger') else req['sandbox']
        thread_params: dict = {
            'cwd': req['workdir'],
            'sandbox': sandbox,
            'approvalPolicy': 'on-request' if req['approval'] == 'approve-for-me' else 'never',
        }
        if req['approval'] == 'approve-for-me':
            thread_params['approvalsReviewer'] = 'auto_review'
        if req.get('model'):
            thread_params['model'] = req['model']
        if sandbox == 'workspace-write':
            roots = list(req.get('add_dirs', []))
            if schema is not None:
                roots.append(req['run_dir'])
            if roots:
                thread_params['config'] = {'sandbox_workspace_write.writable_roots': list(dict.fromkeys(roots))}

        if req.get('resume'):
            if sync_desktop:
                try:
                    client.request('thread/unarchive', {'threadId': req['resume']}, timeout=10)
                except Exception:
                    pass
            busy_deadline = time.monotonic() + 5
            delay = .25
            while True:
                try:
                    resp = client.request('thread/resume', {'threadId': req['resume'], **thread_params})
                    break
                except _AppServerError as exc:
                    if exc.code != -32600 or not writer_busy(exc, req['resume']):
                        raise
                    if (run / 'cancel.request').exists() or time.monotonic() + delay >= busy_deadline:
                        return busy_result(state, req['resume'])
                    state['thread_id'] = req['resume']
                    save_progress(run, state, 'waiting_for_writer', 'thread_busy', event=False)
                    time.sleep(delay)
                    delay = min(1, delay * 2)
        else:
            thread_params['ephemeral'] = bool(req.get('ephemeral', False))
            thread_params['threadSource'] = 'user'
            resp = client.request('thread/start', thread_params)

        thread_obj = resp.get('thread') or {}
        thread_id = str(thread_obj.get('id') or req.get('resume') or '')
        if not thread_id:
            raise RuntimeError('codex app-server did not return a thread id')
        state['thread_id'] = ids['thread'] = thread_id

        if not req.get('resume') and not req.get('ephemeral'):
            title = _derive_thread_title(prompt_text, req.get('lane') or '')
            if title:
                try:
                    client.request('thread/name/set', {'threadId': thread_id, 'name': title}, timeout=10)
                except Exception:
                    pass

        save_progress(run, state, 'starting_turn', event=False)
        input_items = [{'type': 'text', 'text': prompt_text, 'text_elements': []}]
        input_items += [{'type': 'localImage', 'path': path} for path in req.get('input_images', [])]
        turn_params: dict = {'threadId': thread_id, 'input': input_items}
        if schema is not None:
            turn_params['outputSchema'] = schema
        if req.get('effort'):
            turn_params['effort'] = req['effort']
        if (run / 'cancel.request').exists():
            state['status'] = 'interrupted'
            return state

        state['turn_observed'] = True
        save_progress(run, state, 'starting_turn', event=False)
        started = client.request('turn/start', turn_params)
        turn_id = str((started.get('turn') or {}).get('id') or '')
        state['turn_id'] = ids['turn'] = turn_id
        save_progress(run, state, 'running', event=False)
        watcher.start()

        last_received = time.monotonic()
        next_query = last_received + 30

        def recover_turn_from_read(reason_warning: str) -> bool:
            try:
                read_resp = client.request('thread/read', {'threadId': thread_id, 'includeTurns': True}, timeout=15)
                thread = read_resp.get('thread') or {}
                turn = next((item for item in thread.get('turns', []) if isinstance(item, dict) and item.get('id') == turn_id), None)
                if not turn or turn.get('status') not in {'completed', 'interrupted', 'failed'}:
                    return False
                for item in turn.get('items', []):
                    if isinstance(item, dict) and norm(item.get('type')) in {'agentmessage', 'assistantmessage'}:
                        consume_item(item, state)
                state['status'] = turn['status']
                state['turn_terminal'] = turn['status']
                if turn.get('error'):
                    state['errors'].append(str(turn['error']))
                if reason_warning not in state['warnings']:
                    state['warnings'].append(reason_warning)
                save_progress(run, state, 'running', 'turn_reconciled', event=False)
                return True
            except Exception as exc:
                warning = f'app-server turn status query failed: {exc}'
                if warning not in state['warnings']:
                    state['warnings'].append(warning)
                return False

        with (run / 'events.jsonl').open('w', encoding='utf-8') as events:
            while True:
                try:
                    method, body = client.notifications.get(timeout=.25)
                except queue.Empty:
                    if time.monotonic() >= max(next_query, last_received + 30):
                        next_query = time.monotonic() + 30
                        if recover_turn_from_read('app-server terminal turn recovered by thread/read after notification silence'):
                            break
                        save_progress(run, state, 'running', 'turn_reconciling', event=False)
                    continue
                if method == 'eof':
                    if client.proc and client.proc.poll() is not None:
                        state['codex_returncode'] = client.proc.returncode
                    if not state.get('turn_terminal'):
                        state['errors'].append('codex app-server closed before turn/completed')
                    break
                body = dict(body) if isinstance(body, dict) else {}
                last_received = time.monotonic()
                if method in {'item/started', 'item/completed'} and isinstance(body.get('item'), dict) and body['item'].get('type') == 'imageGeneration':
                    body = {**body, 'item': {k: v for k, v in body['item'].items() if k != 'result'}}
                events.write(json.dumps({'method': method, 'params': body}, ensure_ascii=False) + '\n')
                events.flush()
                if method == 'item/completed' and isinstance(body.get('item'), dict):
                    consume_item(body['item'], state)
                    save_progress(run, state, 'running', 'item_completed')
                elif method == 'thread/tokenUsage/updated':
                    raw = (body.get('tokenUsage') or {}).get('last') or {}
                    state['usage'] = {re.sub(r'(?<!^)(?=[A-Z])', '_', k).lower(): v for k, v in raw.items()}
                    save_progress(run, state, 'running', 'usage_updated')
                elif method == 'error':
                    err_msg = body.get('message') or body.get('error') or str(body)
                    state['errors'].append(str(err_msg))
                    save_progress(run, state, 'running', 'error')
                elif method == 'turn/completed':
                    turn = body.get('turn') or {}
                    t_status = str(turn.get('status') or 'failed')
                    state['status'] = t_status
                    state['turn_terminal'] = t_status
                    if turn.get('error'):
                        state['errors'].append(str(turn['error']))
                    save_progress(run, state, 'running', 'turn_completed')
                    break
                else:
                    progress(run, state, 'running', 'notification', event=True)

        if state['status'] == 'completed' and not state['final_message']:
            try:
                read_resp = client.request('thread/read', {'threadId': thread_id, 'includeTurns': True}, timeout=15)
                thread = read_resp.get('thread') or {}
                turn = next((item for item in thread.get('turns', []) if isinstance(item, dict) and item.get('id') == turn_id), {})
                for item in turn.get('items', []):
                    if isinstance(item, dict) and norm(item.get('type')) in {'agentmessage', 'assistantmessage'}:
                        consume_item(item, state)
            except Exception:
                pass
        if state['status'] == 'completed' and not state['final_message']:
            state['status'] = 'failed'
            state['errors'].append('turn completed without a final response')
        (run / 'last-message.md').write_text(state['final_message'], encoding='utf-8')
    finally:
        done.set()
        override_path = run / 'sync_desktop.override'
        if override_path.is_file():
            try:
                raw_ov = override_path.read_text('utf-8').strip().lower()
                if raw_ov in {'1', 'true', 'yes'}:
                    sync_desktop = True
                elif raw_ov in {'0', 'false', 'no'}:
                    sync_desktop = False
            except OSError:
                pass
        state['desktop_synced'] = bool(sync_desktop)
        if ids.get('thread'):
            if not sync_desktop and not req.get('ephemeral'):
                try:
                    client.request('thread/archive', {'threadId': ids['thread']}, timeout=10)
                except Exception as exc:
                    state['warnings'].append(f'could not archive thread for panel-only mode: {exc}')
            try:
                client.request('thread/unsubscribe', {'threadId': ids['thread']}, timeout=5)
            except Exception:
                pass
        try:
            client.close()
        except OSError as exc:
            state['warnings'].append(f'could not close app-server transport cleanly: {exc}')
    return state


def backend_main(run: Path,plan: dict):
    request=plan['request']
    try:
        if request['backend'] == 'app_server':
            func = app_server_backend
        elif request['backend'] == 'sdk':
            func = sdk_backend
        else:
            func = cli_backend
        state=func(request,run,schema=plan['schema'],prompt=plan['prompt'])
    except Exception as exc:
        state = read_json(run/'backend-progress.json') or empty_execution()
        state['status'] = ('status_unknown' if request['backend'] in {'sdk', 'app_server'} and state.get('turn_observed')
                           and not state.get('turn_terminal') else 'failed')
        saved=read_json(run/'progress.json',{})
        state.update({k:saved[k] for k in ('thread_id','turn_id') if saved.get(k)})
        state['errors'].append(f'{type(exc).__name__}: {exc}')
    write_json(run/'backend-result.json', state)
