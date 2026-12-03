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

更多信息见 [Antigravity Hooks](https://antigravity.google/docs/hooks?tab=ide)。
