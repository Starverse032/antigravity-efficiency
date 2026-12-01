#!/usr/bin/env python
"""Validate this Antigravity plugin and exercise its stdio handshake."""
import argparse
import json
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys

sys.dont_write_bytecode = True

SCHEMA = 'https://antigravity.google/schemas/v1/plugin.json'
TOP_LEVEL = {'$schema', 'name', 'displayName', 'version', 'description', 'logo',
             'suggestedPrompts', 'author', 'homepage', 'repository', 'disabled'}
SEMVER = re.compile(r'(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?')
EVENTS = {'PreToolUse', 'PostToolUse', 'Stop'}
OPTIONAL_EVENTS = {'SessionStart'}


def nonblank(value):
    return isinstance(value, str) and bool(value.strip())


def demand(condition, message):
    if not condition:
        raise ValueError(message)


def unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        demand(key not in result, f'duplicate JSON key: {key}')
        result[key] = value
    return result


def jsonc(path):
    raw = path.read_text(encoding='utf-8-sig')
    tokens = r'"(?:\\.|[^"\\])*"|//[^\r\n]*|/\*[\s\S]*?\*/'
    raw = re.sub(tokens, lambda m: ' ' if m[0].startswith('/') else m[0], raw)
    raw = re.sub(r'"(?:\\.|[^"\\])*"|,(?=\s*[}\]])',
                 lambda m: '' if m[0] == ',' else m[0], raw)
    result = json.loads(raw, object_pairs_hook=unique_pairs)
    demand(isinstance(result, dict), 'expected a JSON object')
    return result


def local_file(root, relative):
    demand(nonblank(relative), 'expected a relative file path')
    rel = Path(relative)
    demand(not rel.is_absolute() and not rel.drive and '..' not in rel.parts,
           'path must stay relative to the plugin root')
    path = (root / rel).resolve()
    demand(path.is_relative_to(root) and path.is_file(), f'missing or out-of-root file: {relative}')
    return path


def manifest(root):
    data = jsonc(root/'plugin.json')
    unknown = set(data) - TOP_LEVEL
    demand(not unknown, f'unknown manifest fields: {sorted(unknown)}')
    demand(data.get('$schema', SCHEMA) == SCHEMA, 'unsupported plugin schema')
    name = data.get('name')
    demand(nonblank(name) and re.fullmatch(r'[a-z0-9]+(?:-[a-z0-9]+)*', name), 'invalid plugin name')
    version = data.get('version')
    match = SEMVER.fullmatch(version) if isinstance(version, str) else None
    demand(match and not any(part.isdigit() and len(part) > 1 and part.startswith('0')
                             for part in (match[4] or '').split('.')), 'invalid semver version')
    for key in ('displayName', 'description'):
        demand(nonblank(data.get(key)), f'{key} must be a nonempty string')
    for key in ('homepage', 'repository'):
        if key in data:
            demand(nonblank(data[key]) and data[key].startswith('https://'), f'{key} must be an HTTPS URL string')
    if 'author' in data:
        author = data['author']
        demand(nonblank(author) or (isinstance(author, dict) and nonblank(author.get('name'))
               and not author.keys() - {'name', 'url', 'email'}
               and all(nonblank(v) for v in author.values())
               and author.get('url', 'https://stub').startswith('https://')), 'invalid author')
    if 'disabled' in data:
        demand(type(data['disabled']) is bool, 'disabled must be a boolean')
    logo = local_file(root, data.get('logo'))
    demand(logo.suffix.lower() in {'.svg', '.png', '.jpg', '.jpeg', '.webp'}, 'unsupported logo extension')
    prompts = data.get('suggestedPrompts')
    demand(isinstance(prompts, list) and 1 <= len(prompts) <= 3 and all(nonblank(p) for p in prompts),
           'suggestedPrompts must contain 1–3 nonempty strings')
    return name, version


def skill(root, name='codex-subagent', version=None):
    path = local_file(root, f'skills/{name}/SKILL.md')
    raw = path.read_text(encoding='utf-8-sig')
    match = re.match(r'\A---\r?\n(.*?)\r?\n---(?:\r?\n|$)', raw, re.S)
    demand(match, 'skill must start with YAML frontmatter')
    # Supported subset for this plugin: simple mappings and scalar strings.
    fields = {}
    metadata = {}
    in_metadata = False
    for line in match[1].splitlines():
        if not line.strip() or line.lstrip().startswith('#'):
            continue
        item = re.fullmatch(r'(  )?([a-zA-Z][\w-]*):(?: +(.*))?', line)
        demand(item, 'malformed skill frontmatter mapping')
        indent, key, value = item.groups()
        demand(not indent or in_metadata, 'unexpected indentation in frontmatter')
        target = metadata if indent else fields
        demand(key not in target, 'duplicate frontmatter key')
        in_metadata = key == 'metadata' if not indent else in_metadata
        if in_metadata and not indent:
            demand(value is None, 'metadata must be a nested mapping')
            target[key] = metadata
            continue
        demand(nonblank(value), 'frontmatter values must be nonempty scalars')
        if value.startswith('"'):
            value = json.loads(value)
        elif value.startswith("'"):
            demand(len(value) > 1 and value.endswith("'"), 'unbalanced YAML quotes')
            value = value[1:-1].replace("''", "'")
        else:
            demand(not re.search(r'[:]\s|^[\[\]{},&*!>|@\x60#]', value), 'unsupported YAML scalar')
        demand(nonblank(value), 'frontmatter values must be strings')
        target[key] = value
    demand(not fields.keys() - {'name', 'description', 'license', 'metadata', 'compatibility'},
           'unknown skill frontmatter key')
    demand(fields.get('name') == name and nonblank(fields.get('description')), 'invalid skill name or description')
    demand(fields.get('license') == 'MIT' and nonblank(fields.get('compatibility')), 'missing license or compatibility')
    demand(nonblank(metadata.get('version')) and (version is None or metadata['version'] == version),
           'skill metadata version must match the manifest')


def rule(root):
    path = root/'rules/AGENTS.md'
    if path.is_file():
        data = local_file(root, 'rules/AGENTS.md').read_bytes()
        demand(len(data) <= 24000, 'rule exceeds 24000 bytes')
        demand(not re.match(r'\A\s*---(?:\r?\n|$)', data.decode('utf-8-sig')), 'always-on rule cannot have YAML frontmatter')


def hooks(root, name='antigravity-efficiency'):
    group = jsonc(root/'hooks.json').get(name)
    demand(isinstance(group, dict), 'missing hook group')
    keys = group.keys() - {'enabled'}
    demand(EVENTS <= keys and keys <= (EVENTS | OPTIONAL_EVENTS), 'missing or unknown lifecycle events')
    if 'enabled' in group:
        demand(type(group['enabled']) is bool, 'hook group enabled flag must be boolean')
    for event in sorted(keys):
        entries = group[event]
        demand(isinstance(entries, list) and entries, f'{event} must be a nonempty array')
        if event not in {'Stop', 'SessionStart'}:
            handlers = []
            for entry in entries:
                demand(isinstance(entry, dict) and nonblank(entry.get('matcher')), f'invalid {event} matcher')
                re.compile(entry['matcher'])
                demand(isinstance(entry.get('hooks'), list) and entry['hooks'], f'missing handlers for {event}')
                handlers.extend(entry['hooks'])
        else:
            handlers = entries
        for handler in handlers:
            demand(isinstance(handler, dict) and handler.get('type') == 'command'
                   and nonblank(handler.get('command'))
                   and type(handler.get('timeout')) is int and 1 <= handler['timeout'] <= 5,
                   f'invalid {event} command handler')
            args = shlex.split(handler['command'])
            demand(len(args) == 3 and args[0] == 'python' and args[1].startswith('./') and args[2] == event,
                   f'{event} must use a relative Python script')
            local_file(root, args[1])


def mcp(root):
    servers = jsonc(root/'mcp_config.json').get('mcpServers')
    demand(isinstance(servers, dict) and set(servers) == {'codex'}, 'expected one codex server')
    server = servers['codex']
    demand(isinstance(server, dict) and server.get('command') == 'python', 'expected python stdio command')
    args = server.get('args')
    demand(args == ['\u0024{PLUGIN_ROOT}/scripts/mcp_server.py'], 'missing PLUGIN_ROOT MCP script')
    env = server.get('env', {})
    demand(isinstance(env, dict) and env == {'PYTHONDONTWRITEBYTECODE': '1'}, 'unexpected MCP environment fields')
    return local_file(root, args[0].split('/', 1)[1])


def handshake(root, script):
    commands = [
        {'jsonrpc':'2.0', 'id':1, 'method':'initialize',
         'params':{'protocolVersion':'2025-11-25',
                   'capabilities':{'extensions':{'io.modelcontextprotocol/ui':{'mimeTypes':['text/html;profile=mcp-app']}}},
                   'clientInfo':{'name':'plugin-validator', 'version':'1'}}},
        {'jsonrpc':'2.0', 'method':'notifications/initialized'},
        {'jsonrpc':'2.0', 'id':2, 'method':'tools/list'},
        {'jsonrpc':'2.0', 'id':3, 'method':'resources/list'},
        {'jsonrpc':'2.0', 'id':4, 'method':'resources/read',
         'params':{'uri':'ui://antigravity-efficiency/monitor.html'}},
    ]
    data = ''.join(json.dumps(command)+'\n' for command in commands).encode('utf-8')
    python = shutil.which('python') or sys.executable
    result = subprocess.run([python, '-B', str(script)], cwd=root, input=data,
                            capture_output=True, timeout=12)
    demand(result.returncode == 0, f'MCP process returned exit {result.returncode}')
    messages = [json.loads(line) for line in result.stdout.decode('utf-8').splitlines()]
    demand(len(messages) == 4 and [msg.get('id') for msg in messages] == [1, 2, 3, 4],
           'invalid initialize/tools/resources response')
    init_res = messages[0].get('result', {})
    demand(init_res.get('protocolVersion') == '2025-11-25',
           'MCP protocol negotiation failed')
    demand('resources' in init_res.get('capabilities', {}),
           'MCP server must declare resources capability for MCP App')
    tools = messages[1].get('result', {}).get('tools', [])
    expected = {'codex_run','codex_start','codex_wait','codex_status','codex_cancel',
                'codex_list_threads','codex_doctor','codex_task_state','codex_config',
                'codex_panel','codex_panel_data','codex_panel_send'}
    demand(len(tools) == len(expected) and {tool['name'] for tool in tools} == expected,
           'MCP server must expose the twelve expected tools')
    by_name = {tool['name']: tool for tool in tools}
    panel_meta = by_name['codex_panel'].get('_meta', {})
    demand(panel_meta.get('ui', {}).get('resourceUri') == 'ui://antigravity-efficiency/monitor.html',
           'codex_panel must declare ui.resourceUri')
    entrypoints = panel_meta.get('com.google.antigravity/ui', {}).get('entrypoints', [])
    demand({e.get('type') for e in entrypoints} >= {'aux_pane', 'global'},
           'codex_panel must expose aux_pane and global entrypoints')
    demand(by_name['codex_panel_data'].get('_meta', {}).get('ui', {}).get('visibility') == ['app'],
           'codex_panel_data must restrict visibility to app')
    demand(by_name['codex_panel_send'].get('_meta', {}).get('ui', {}).get('visibility') == ['app'],
           'codex_panel_send must restrict visibility to app')
    resources = messages[2].get('result', {}).get('resources', [])
    demand(any(r.get('uri') == 'ui://antigravity-efficiency/monitor.html'
               and r.get('mimeType') == 'text/html;profile=mcp-app' for r in resources),
           'resources/list must include the MCP App HTML resource')
    contents = messages[3].get('result', {}).get('contents', [])
    demand(len(contents) == 1 and contents[0].get('mimeType') == 'text/html;profile=mcp-app',
           'resources/read must return text/html;profile=mcp-app')
    html = contents[0].get('text', '')
    demand(html.startswith('<!DOCTYPE html>') and '__MCP_EXT_APPS__' in html and len(html.encode('utf-8')) < 10*1024*1024,
           'invalid or oversized MCP App HTML bundle')
    return python


def inspect(root, probe=True):
    report = []

    def check(name, callback):
        try:
            value = callback()
            report.append({'name':name,'status':'PASS','detail':''})
            return value
        except (OSError, ValueError, TypeError, KeyError, AttributeError, re.error, subprocess.SubprocessError) as exc:
            report.append({'name':name,'status':'FAIL','detail':str(exc)})
            return None

    data = check('plugin.json', lambda: manifest(root))
    name, version = data or ('antigravity-efficiency', None)
    if (root/'SKILL.md').exists():
        report.append({'name':'SKILL.md','status':'WARN','detail':'legacy root Skill is ignored by Antigravity'})
    check('skills/codex-subagent/SKILL.md', lambda: skill(root,'codex-subagent',version))
    check('rules/AGENTS.md', lambda: rule(root))
    check('hooks.json', lambda: hooks(root, name))
    script = check('mcp_config.json', lambda: mcp(root))
    if probe and script:
        python = check('MCP initialize + tools/list + UI app (12 tools)', lambda: handshake(root,script))
        if python:
            report[-1]['detail'] = f'Python: {python}'
    return report


def print_checks(report):
    for row in report:
        detail = f' · {row["detail"]}' if row['detail'] else ''
        print(f'[{row["status"]}] {row["name"]}{detail}')
    errors = sum(row['status'] == 'FAIL' for row in report)
    warnings = sum(row['status'] == 'WARN' for row in report)
    print(f'{errors} failure(s), {warnings} warning(s)')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', nargs='?', default='.')
    parser.add_argument('--strict', action='store_true')
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args()
    report = inspect(Path(args.directory).resolve())
    failed = any(row['status'] == 'FAIL' or args.strict and row['status'] == 'WARN' for row in report)
    if args.json:
        print(json.dumps({'ok':not failed,'checks':report},ensure_ascii=True))
    else:
        print_checks(report)
    return int(failed)


if __name__ == '__main__':
    raise SystemExit(main())
