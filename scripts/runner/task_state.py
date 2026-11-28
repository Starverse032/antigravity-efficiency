"""Explicit conversation state, serialized across the hooks and MCP server."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import time

from .plugin_config import read_object
from .store import write_json

FIELDS = ('acceptance_criteria', 'pending_items', 'completed_items', 'active_runs', 'blockers')
ACTIONS = {'set', 'update', 'get', 'complete', 'clear'}


def task_root():
    override = os.environ.get('CODEX_SUBAGENT_TASK_STATE_DIR')
    if override:
        return Path(override).expanduser().resolve()
    base = os.environ.get('PLUGIN_DATA')
    return (Path(base).expanduser().resolve() if base else Path.home() / '.codex-subagent') / 'tasks'


class Tasks:
    def __init__(self, root=None):
        self.root = Path(root) if root is not None else task_root()

    def path(self, conversation):
        if (not isinstance(conversation, str) or not conversation.strip()
                or len(conversation) > 240 or any(ord(c) < 32 for c in conversation)):
            raise ValueError('conversation_id must be a nonempty identifier of at most 240 characters')
        return self.root / (hashlib.sha256(conversation.encode('utf-8')).hexdigest() + '.json')

    @contextmanager
    def mutex(self):
        self.root.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.root / 'tasks.lock.sqlite3', timeout=.5)
        try:
            db.execute('BEGIN IMMEDIATE')
            yield
            db.commit()
        finally:
            db.close()

    def command(self, action, conversation, limits, **fields):
        if action not in ACTIONS:
            raise ValueError('unknown task state action')
        path = self.path(conversation)
        if action == 'get':
            return read_object(path, {}) or None
        if action == 'clear':
            if path.exists():
                with self.mutex():
                    path.unlink(missing_ok=True)
            return None
        with self.mutex():
            state = read_object(path, {})
            if action == 'set':
                if not limits['enabled']:
                    raise ValueError('continuous execution is disabled')
                if state.get('status') == 'active':
                    raise ValueError('update the existing active task before starting another')
                state = {key: [] for key in FIELDS}
                state.update(status='active', conversationId=conversation, createdAt=time.time(),
                             continuations=0, consecutiveFailures=0,
                             maxContinuations=limits['maxContinuations'], runStatuses={})
            elif state.get('status') != 'active':
                raise ValueError('no active task for this conversation')
            if action in {'set', 'update'}:
                if 'goal' in fields or action == 'set':
                    goal = fields.get('goal')
                    if not isinstance(goal, str) or not goal.strip() or len(goal) > 4000:
                        raise ValueError('goal must be a nonempty string of at most 4000 characters')
                    state['goal'] = goal
                for name in FIELDS:
                    if name in fields:
                        items = fields[name]
                        if (not isinstance(items, list) or len(items) > 32
                                or not all(isinstance(x, str) and x.strip() and len(x) <= 1200 for x in items)):
                            raise ValueError(f'invalid list for {name}')
                        state[name] = list(dict.fromkeys(items))
                if action == 'set' and not state['acceptance_criteria']:
                    raise ValueError('acceptance_criteria is required for set')
                if 'max_continuations' in fields:
                    maximum = fields['max_continuations']
                    if type(maximum) is not int or not 0 <= maximum <= limits['maxContinuations']:
                        raise ValueError('max_continuations exceeds configured bounds')
                    state['maxContinuations'] = maximum
            else:
                state['status'] = 'complete'
            self.save(path, state)
            return state

    @staticmethod
    def save(path, state):
        state['lastUpdatedAt'] = time.time()
        if len(json.dumps(state,ensure_ascii=False,indent=2)) >= 125000:
            raise ValueError('task state exceeds its storage limit')
        write_json(path, state, attempts=8)

    @staticmethod
    def observe_runs(state, state_dir):
        # Only inspect recorded runs inside the shared runner directory.
        root = (state_dir / 'runs').resolve()
        statuses = {}
        active = False
        for name in state.get('active_runs', []):
            path = Path(name).resolve()
            if path.parent != root:
                statuses[name] = 'unknown'
                continue
            try:
                result_file = path / 'result.json'
                if result_file.resolve() != result_file:
                    continue
                status = read_object(result_file, {}).get('status', 'unknown')
                if status in {'running', 'queued'}:
                    from .cli import read_result
                    status = read_result(path)['status']
            except (ValueError, OSError):
                status = 'unknown'
            statuses[name] = status
            active |= status in {'queued', 'running'}
        state['runStatuses'] = statuses
        return active

    def post(self, payload, state_dir):
        path = self.path(payload.get('conversationId'))
        if not path.is_file():
            return
        with self.mutex():
            state = read_object(path, {})
            if state.get('status') != 'active':
                return
            previous = state.get('runStatuses', {})
            self.observe_runs(state, state_dir)
            transitions = [status for name, status in state['runStatuses'].items()
                           if status != previous.get(name) and status in {
                               'failed','timeout','internal_error','verification_failed',
                               'thread_busy','status_unknown','lost','image_missing',
                           }]
            error = payload.get('error') or (transitions[-1] if transitions else None)
            if error:
                signature = hashlib.sha256(repr(error)[:4096].encode('utf-8')).hexdigest()
                count = state.get('consecutiveFailures', 0)
                state['consecutiveFailures'] = count + 1 if state.get('lastFailure') == signature else 1
                state['lastFailure'] = signature
            else:
                state['consecutiveFailures'] = 0
                state.pop('lastFailure', None)
            self.save(path, state)

    def stop(self, payload, limits, state_dir):
        if (not limits['enabled'] or payload.get('terminationReason') != 'NO_TOOL_CALL'
                or payload.get('continuationActive', False) is not False or payload.get('error')):
            return {}
        path = self.path(payload.get('conversationId'))
        if not path.is_file():
            return {}
        with self.mutex():
            state = read_object(path, {})
            if (state.get('status') != 'active' or state.get('blockers')
                    or state['continuations'] >= min(state['maxContinuations'], limits['maxContinuations'])
                    or state['consecutiveFailures'] >= limits['maxConsecutiveFailures']
                    or time.time() - state['createdAt'] >= limits['maxDurationMinutes'] * 60):
                return {}
            execution = payload.get('executionNum')
            if execution is not None and state.get('lastContinuationExecution') == execution:
                return {}
            active = self.observe_runs(state, state_dir)
            if not state.get('pending_items') and not active:
                return {}
            state['continuations'] += 1
            state['lastContinuationExecution'] = execution
            self.save(path, state)
            return {'decision': 'continue',
                    'reason': '当前任务仍有未完成项。请核对已登记的验收条件，完成后更新任务状态。'}
