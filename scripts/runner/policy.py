"""Narrow, deterministic permission hints for known Antigravity tool calls."""
import os
from pathlib import Path
import re

SERVER = 'antigravity-efficiency_codex'
LEGACY_SERVERS = {'codex-subagent_codex', 'codex'}
READ_TOOLS = {
    'codex_status', 'codex_wait', 'codex_list_threads',
    'codex_doctor', 'codex_config', 'codex_panel', 'codex_panel_data',
}
DELEGATION_TOOLS = {'codex_run', 'codex_start', 'codex_cancel'}
TOOLS = READ_TOOLS | DELEGATION_TOOLS | {'codex_task_state'}

# Reject quoting and expansion as well as common shell operators. Approved
# commands use simple tokens; ambiguous calls retain native review.
UNSAFE_SYNTAX = re.compile(r'[&|;<>$\x60\r\n{}%!"\'\\*?\[\]()]')
SENSITIVE = re.compile(r'\.env|\.ssh|id_rsa|auth\.json|credential|secret|token|config\.json|\.codex|\.gemini', re.I)
DANGEROUS = re.compile(r'\b(?:rm|del|erase|rmdir|rd|mv|move|curl|wget|iwr|pip|taskkill|invoke-webrequest|stop-process|remove-item)\b|git\s+(?:push|reset|clean|checkout)\b|npm\s+install\b|pnpm\s+add\b', re.I)
SAFE_TOKEN = re.compile(r'[A-Za-z0-9_./:=+-]+')
GIT_QUERY_FLAGS = {
    'git status': {'--short', '--porcelain', '--branch'},
    'git diff': {'--stat', '--name-only', '--name-status', '--cached', '--no-ext-diff', '--no-textconv'},
    'git log': {'--oneline', '--stat', '--name-only', '--no-ext-diff', '--no-textconv'},
    'git branch': {'--list', '-a', '--all', '-r', '--remotes', '--show-current', '-v', '-vv'},
}


def plugin_tool(call):
    name, args = call.get('name'), call.get('args', {})
    if not isinstance(name, str) or not isinstance(args, dict):
        return None, {}
    if name == 'call_mcp_tool' and args.get('ServerName') in {SERVER, *LEGACY_SERVERS}:
        tool = args.get('ToolName')
        inputs = args.get('Arguments', args.get('ToolArgs', args.get('ToolArguments',
                           args.get('Parameters', {}))))
    else:
        servers = (SERVER, 'codex-subagent_codex')
        tool = next((t for t in TOOLS for srv in servers if name in {
            f'mcp__{srv}__{t}', f'{srv}/{t}', f'mcp_{srv}_{t}', f'{srv}_{t}'
        }), None)
        inputs = args
    return (tool if isinstance(tool, str) and tool in TOOLS else None), (
        inputs if isinstance(inputs, dict) else {})


def trusted_cwd(raw, workspaces):
    path = Path(raw).expanduser()
    if not path.is_absolute():
        return False
    cwd = os.path.normcase(str(path.resolve(strict=True)))
    for raw_root in workspaces:
        root = Path(raw_root).expanduser()
        if root.is_absolute():
            base = os.path.normcase(str(root.resolve(strict=True)))
            if Path(cwd).is_relative_to(base):
                return True
    return False


def command_resource(args, settings):
    if not settings['autoApproveSafeCommands'] or args.get('BypassSandbox', False) is not False:
        return None
    cwd = args.get('Cwd', args.get('cwd'))
    line = args.get('CommandLine', args.get('command'))
    if not isinstance(cwd, str) or not isinstance(line, str) or len(line) > 4096:
        return None
    if UNSAFE_SYNTAX.search(line) or SENSITIVE.search(line) or DANGEROUS.search(line):
        return None
    if not trusted_cwd(cwd, settings['trustedWorkspaces']):
        return None
    words = line.split()
    if not words or any(not SAFE_TOKEN.fullmatch(word) for word in words):
        return None
    for prefix in settings['allowedCommandPrefixes']:
        pattern = prefix.split()
        if (not pattern or any(not SAFE_TOKEN.fullmatch(word) for word in pattern)
                or words[:len(pattern)] != pattern):
            continue
        rest = words[len(pattern):]
        if prefix in GIT_QUERY_FLAGS:
            if not set(rest) <= GIT_QUERY_FLAGS[prefix]:
                continue
            # These flags switch off configured executable Git diff integrations.
            if prefix in {'git diff', 'git log'} and not {'--no-ext-diff','--no-textconv'} <= set(rest):
                continue
        elif rest:
            continue  # test runners can interpret extra flags as executable code
        return f'command({" ".join(words)})'
    return None


def pre_tool_use(payload, config):
    result = {'decision': 'allow'}
    try:
        settings = config['approvalAssist']
        if not settings['enabled']:
            return result
        call = payload.get('toolCall', {})
        args = call.get('args')
        tool, inputs = plugin_tool(call)
        resource = None
        if tool in READ_TOOLS or (tool == 'codex_task_state' and inputs.get('action') == 'get'):
            if settings['autoApproveReadOnlyPluginTools']:
                resource = f'mcp({SERVER}/{tool})'
        elif tool in DELEGATION_TOOLS and settings['autoApproveCodexDelegation']:
            # Inline acceptance commands execute with host permissions. Keep
            # those calls in native review even when delegation is enabled.
            required = ('run_dir',) if tool == 'codex_cancel' else ('workdir','task')
            if all(isinstance(inputs.get(key),str) and inputs[key].strip() for key in required) and not inputs.get('checks'):
                resource = f'mcp({SERVER}/{tool})'
        elif call.get('name') == 'run_command' and isinstance(args, dict):
            if payload.get('BypassSandbox', False) is False:
                resource = command_resource(args, settings)
        if resource:
            result['permissionOverrides'] = [resource]
    except (ValueError, OSError, RuntimeError, TypeError, AttributeError, KeyError):
        pass
    return result
