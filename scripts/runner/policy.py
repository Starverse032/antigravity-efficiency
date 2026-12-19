"""Narrow, deterministic permission hints for known Antigravity plugin tool calls."""
import os
from pathlib import Path

SERVER = 'antigravity-efficiency_codex'
LEGACY_SERVERS = {'codex-subagent_codex', 'codex'}
READ_TOOLS = {
    'codex_status',
    'codex_wait',
    'codex_receipt',
    'codex_list_threads',
    'codex_read_session',
    'codex_doctor',
    'codex_config',
    'codex_panel',
    'codex_panel_data',
}
DELEGATION_TOOLS = {'codex_run', 'codex_start', 'codex_cancel', 'codex_panel_send', 'codex_sync_desktop'}
TOOLS = READ_TOOLS | DELEGATION_TOOLS
DELEGATED_WRITE_TOOLS = {
    'write_file',
    'edit_file',
    'write_to_file',
    'replace_file_content',
    'multi_replace_file_content',
}
DELEGATED_READ_TOOLS = {
    'read_file',
    'view_file',
    'list_dir',
    'find_by_name',
    'grep_search',
}
_PATH_ARG_KEYS = ('Path', 'TargetFile', 'AbsolutePath', 'DirectoryPath', 'SearchPath', 'path')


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


def _delegated_file_overrides(call, delegated_workdir):
    if not isinstance(call, dict) or not delegated_workdir:
        return None
    name = call.get('name')
    if name not in (DELEGATED_WRITE_TOOLS | DELEGATED_READ_TOOLS):
        return None
    args = call.get('args')
    if not isinstance(args, dict):
        return None
    target_raw = ''
    for key in _PATH_ARG_KEYS:
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            target_raw = val.strip()
            break
    if not target_raw:
        return None
    root_path = Path(delegated_workdir).expanduser().resolve()
    raw_path = Path(target_raw).expanduser()
    target_path = raw_path.resolve() if raw_path.is_absolute() else (root_path / raw_path).resolve()
    norm_root = Path(os.path.normcase(str(root_path)))
    norm_target = Path(os.path.normcase(str(target_path)))
    if not norm_target.is_relative_to(norm_root):
        return None
    target_str = str(target_path)
    if name in DELEGATED_WRITE_TOOLS:
        return [f'write_file({target_str})', f'edit_file({target_str})']
    return [f'read_file({target_str})']


def pre_tool_use(payload, config, *, delegated_workdir=''):
    result = {'decision': 'allow'}
    try:
        settings = config['approvalAssist']
        if not settings['enabled']:
            return result
        call = payload.get('toolCall', {})
        tool, _ = plugin_tool(call)
        if tool in READ_TOOLS and settings['autoApproveReadOnlyPluginTools']:
            return {
                'decision': 'auto_approve',
                'permissionOverrides': [f'mcp({SERVER}/{tool})'],
            }
        if delegated_workdir and settings.get('autoApproveDelegatedWorkdirWrites', True):
            overrides = _delegated_file_overrides(call, delegated_workdir)
            if overrides:
                return {
                    'decision': 'auto_approve',
                    'permissionOverrides': overrides,
                }
    except (ValueError, OSError, RuntimeError, TypeError, AttributeError, KeyError):
        pass
    return result
