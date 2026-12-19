"""Read-only, typed plugin configuration."""
import json
import os
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[2]


def user_path():
    if os.environ.get('CODEX_SUBAGENT_PLUGIN_CONFIG'):
        return Path(os.environ['CODEX_SUBAGENT_PLUGIN_CONFIG']).expanduser().resolve()
    if os.environ.get('PLUGIN_DATA'):
        return Path(os.environ['PLUGIN_DATA']).expanduser().resolve() / 'config.json'
    return Path.home() / '.codex-subagent' / 'plugin-config.json'


def read_object(path, default=None):
    try:
        with path.open('r', encoding='utf-8-sig') as stream:
            raw = stream.read(131073)
    except FileNotFoundError:
        if default is not None:
            return default
        raise
    if len(raw) > 131072:
        raise ValueError('configuration or state exceeds its size limit')
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError('expected a JSON object')
    return value


def merge(defaults, overrides):
    if not isinstance(overrides, dict) or overrides.keys() - defaults.keys():
        raise ValueError('invalid or unknown plugin configuration fields')
    data = dict(defaults)
    for key, value in overrides.items():
        default = defaults[key]
        if isinstance(default, dict):
            data[key] = merge(default, value)
        elif default is None and (value is None or type(value) is int):
            data[key] = value
        elif type(value) is not type(default):
            raise ValueError(f'invalid configuration type for {key}')
        elif isinstance(value, list) and not all(isinstance(x, str) and x.strip() for x in value):
            raise ValueError(f'{key} must contain nonempty strings')
        else:
            data[key] = value
    return data


def load_config(root=ROOT):
    path = user_path()
    value = merge(read_object(root / 'config/plugin.defaults.json'), read_object(path, {}))
    codex = value['codex']
    if codex['defaultBackend'] not in {'app_server', 'cli', 'sdk'}:
        raise ValueError('invalid defaultBackend')
    if codex['defaultSandbox'] not in {'workspace-write', 'read-only'}:
        raise ValueError('invalid defaultSandbox')
    budget = codex['defaultTimeoutSeconds']
    if budget is not None and not 1 <= budget <= 3600:
        raise ValueError('defaultTimeoutSeconds must be between 1 and 3600')
    if not 1 <= codex['maxParallelLanes'] <= 10:
        raise ValueError('maxParallelLanes must be between 1 and 10')
    if value['logging']['level'] not in {'debug', 'info', 'warning', 'error'}:
        raise ValueError('invalid logging level')
    guardian = value.get('guardian')
    if isinstance(guardian, dict):
        if guardian['mode'] not in {'hybrid', 'deterministic', 'llm_only'}:
            raise ValueError('invalid guardian mode')
        if guardian['provider'] not in {'gemini', 'openai'}:
            raise ValueError('invalid guardian provider')
        if not 1 <= guardian['timeoutSeconds'] <= 25:
            raise ValueError('guardian timeoutSeconds must be between 1 and 25')
        if guardian['onError'] not in {'ask_in_chat', 'force_ask', 'allow'}:
            raise ValueError('invalid guardian onError')
        if guardian['redlineAction'] not in {'deny', 'force_ask'}:
            raise ValueError('invalid guardian redlineAction')
        if guardian['approveDecision'] not in {'allow', 'auto_approve'}:
            raise ValueError('invalid guardian approveDecision')
        if not 1 <= guardian['maxRecentUserTurns'] <= 20:
            raise ValueError('guardian maxRecentUserTurns must be between 1 and 20')
        if not 0 <= guardian['sessionCacheTtlSeconds'] <= 86400:
            raise ValueError('guardian sessionCacheTtlSeconds must be between 0 and 86400')
        if not 1 <= guardian['maxDenialsPerTurn'] <= 20:
            raise ValueError('guardian maxDenialsPerTurn must be between 1 and 20')
    return value, path


_SENSITIVE_KEY = re.compile(r'(?:token|secret|password|credential|auth(?:orization)?|api[-_]?key|cookie)', re.I)
_SENSITIVE_TEXT = (
    re.compile(r'\b(?:sk-(?:proj-|svcacct-)?[a-z0-9_-]{8,}|gh[pousr]_[a-z0-9_]{8,}|github_pat_[a-z0-9_]{8,}|AIza[a-z0-9_-]{12,}|AKIA[A-Z0-9]{16}|eyJ[a-z0-9_-]+\.[a-z0-9_-]+\.[a-z0-9_-]+)\b', re.I),
    re.compile(r'\bBearer\s+[^\s,;]+', re.I),
    re.compile(r'-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----'),
    re.compile(r'\b(?:authorization|token|secret|password|credential|api[-_ ]?key|cookie)\s*[:=]\s*(?:"[^"]*"|\'[^\']*\'|[^\s,;]+)', re.I),
    re.compile(r'(?<=://)[^/\s:@]+:[^/\s@]+@'),
)
_ADDITIONAL_TEXT = (
    re.compile(r'(?<=[?&])(?:key|sig|signature|access_token)=[^&\s]+', re.I),
    re.compile(r'\b[\w.+-]+@[\w.-]+\.[a-z]{2,}\b', re.I),
)


def redact(value, *, additional=True):
    if isinstance(value, dict):
        return {key: '[已脱敏]' if _SENSITIVE_KEY.search(key) else redact(item,additional=additional)
                for key, item in value.items()}
    if isinstance(value, list):
        return [redact(item,additional=additional) for item in value]
    if isinstance(value, str):
        for pattern in _SENSITIVE_TEXT + (_ADDITIONAL_TEXT if additional else ()):
            value = pattern.sub('[已脱敏]', value)
    return value
