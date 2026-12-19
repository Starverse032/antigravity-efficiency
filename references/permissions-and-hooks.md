# 权限与 Hooks

## 配置位置

依次查找 `CODEX_SUBAGENT_PLUGIN_CONFIG`、`$PLUGIN_DATA/config.json`、`~/.codex-subagent/plugin-config.json`。第一个已指定的路径决定覆盖文件位置。文件缺失时使用默认值，部分字段用 [默认配置](../config/plugin.defaults.json) 深度合并。插件工具只能读配置。配置类型无效时，`codex_doctor` 会报告问题，权限 Hook 会交回原生审批。

- `codex` 控制默认后端、沙箱、执行超时、共享状态目录和插件允许的并发槽数。共享调度全局上限为 10。
- `approvalAssist` 控制精确权限提示。按默认策略，`codex_wait`、`codex_status`、`codex_panel`、`codex_panel_data` 等只读查询和 `codex_task_state` 的 `get` 动作可获辅助许可。委派、取消、带宿主验收命令的调用、任务状态写操作与 Shell 命令仍经过原生权限。
- `continuousExecution` 默认关闭，只有配置覆盖明确设为 `enabled: true` 才生效。它控制延续的次数、时长和相同失败上限。任务状态在 `CODEX_SUBAGENT_TASK_STATE_DIR`、`$PLUGIN_DATA/tasks` 或 `~/.codex-subagent/tasks`。
- `logging` 控制 MCP 诊断级别和附加脱敏。凭据模式始终脱敏。原始本地运行日志仍应按工作区权限管理。

## 生命周期

`PreToolUse` 检查结构化工具调用，权限提示精确到工具或命令。即使启用命令辅助，也需要可信目录和允许的完整词前缀，且不能出沙箱、使用 Shell 复合语法或启用不受支持的参数。测试、构建和 lint 可能执行仓库维护的代码，启用前应确认目录和脚本可信。许可无法确定时保留 Antigravity 审批。

显式启用持续执行后，`PostToolUse` 只更新已登记的活跃任务。它使用宿主报告的错误与 runner 结果文件维护失败计数和运行状态。使用 `codex_task_state set` 时提供真实会话 ID、目标和验收条件，之后用 `update` 更新未完成项或登记接单返回的运行目录。完成时 `complete` 或 `clear`。

默认 `Stop` 不要求续跑。显式启用后，它只在 `NO_TOOL_CALL`、无重入、存在未完成工作、无阻塞且未达限时才请求继续。官方示例还展示了 `model_stop`，发出该值的客户端会正常结束。部署时需核对目标客户端事件。用户取消与错误一律正常结束。

## Approval Guardian（自动审批 + 大白话对话确认）

插件在 `PreToolUse` Hook 中内置了纯标准库三层审批网关 `runner/guardian.py`：

- **Layer 0 静态硬红线**：递归删除系统/用户主目录、磁盘格式化、远端脚本管道执行、读取 SSH 私钥/凭据以及 `guardian.extraHardDenyPatterns`，直接拦截（`deny` 或 `force_ask`），不受提示词或模型评审覆盖。
- **Layer 1 确定性快路径**：只读工具、工作区/artifact/可信目录内的非敏感写入、沙箱内安全只读/构建/测试命令、会话缓存命中，以及对 `pending` 请求的明确肯定回复，零模型开销直接放行。修改 `hooks.json`、`guardian.py`、`plugin_hooks.py`、`policy.py`、`plugin-config.json` 属于自保护操作，不会走快路径。
- **Layer 2 轻量 HTTP 模型评审**：灰区操作通过 `gemini` 或 `openai` 兼容 HTTP API 评审（发送前自动脱敏），只读取 `transcript.jsonl` 中的 `USER_EXPLICIT` / `USER_INPUT` 消息以防提示词注入。需要审批时返回 `decision: "deny"` + 三段式中文大白话说明，避免弹出命令行审批框；模型 API 不可用或超时默认 fail-closed（`onError: "ask_in_chat"`）。

### 宿主机模式建议（Windows 实测）

- **`Auto` 模式**：`PreToolUse` 返回 `deny` + 中文 `reason` 可无弹窗拦截；但对 `.gemini/` 等宿主保护路径，`Auto` 仍会弹窗（即使返回 `auto_approve` + `permissionOverrides`）。
- **`Turbo` 模式 + Guardian**：可彻底消除常规命令行和 `.gemini/` 弹窗，同时由 Guardian `PreToolUse`（`deny` / `force_ask`）保留硬红线和大白话对话确认；建议在 Antigravity 全局 `Deny` 中同步配置极少数最致命命令作为双重兜底。

### 常用配置命令

```bash
python scripts/setup_guardian.py --status
python scripts/setup_guardian.py --provider gemini --model gemini-2.5-flash-lite --api-key YOUR_KEY
python scripts/setup_guardian.py --provider openai --base-url https://api.openai.com/v1 --model gpt-4o-mini --api-key YOUR_KEY
python scripts/setup_guardian.py --test
python scripts/setup_guardian.py --audit 20
python scripts/setup_guardian.py --clear-cache
```

更多信息见 [Antigravity Hooks](https://antigravity.google/docs/hooks?tab=ide)。
