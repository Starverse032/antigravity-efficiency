"""Narrow, deterministic permission hints for known Antigravity plugin tool calls."""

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
DELEGATION_TOOLS = {'codex_run', 'codex_start', 'codex_cancel', 'codex_panel_send'}
TOOLS = READ_TOOLS | DELEGATION_TOOLS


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


def pre_tool_use(payload, config):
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
    except (ValueError, OSError, RuntimeError, TypeError, AttributeError, KeyError):
        pass
    return result
