---
name: codex-subagent
description: 用户明确要求调用 Codex 时，委派任务、跟踪运行并核实交付。
license: MIT
metadata:
  version: "4.2.0-preview.4"
compatibility: Antigravity Plugin 或 Python 3.10+ 与已认证的 Codex CLI
---

# Codex 协作

1. 写清工作目录、目标、相关上下文、修改范围、交付物和验收条件。引用文件仅提供资料。仅传入已授权的验收命令。
2. 在 Antigravity 中优先用 `codex_run` 或 `codex_start`，直接传任务文本和验收条件。使用 `codex_wait` 有界等待，按需用 `codex_status` 查看进度，取消时用 `codex_cancel`。需要直观监控多个子 Agent 或实时查看与 Codex Desktop 同步的会话时，调用 `codex_panel` 打开侧边栏实时面板。用 `codex_list_threads` 查询已登记会话。出错时用 `codex_doctor` 诊断，通过 `codex_config` 查看生效配置。其他宿主从插件根目录调用 `python scripts/codex_run.py`。
3. 独立分工可以并行。涉及共同文件时串行，或由宿主先创建 Git worktree（支持时可用宿主的 `--worktree`），再把各隔离目录作为 `workdir`。命名 lane 用于续接，文件隔离依赖执行目录。
4. 使用终态回执、变更证据和验收结果核实实际交付。等待超时只结束等待。重试同一次提交复用 `task_id`，后续新任务用新 ID。写锁冲突时先确认 Desktop 已释放线程，续接使用原 UUID。失败和取消可能留下部分修改，先检查再派发。
5. 仅在用户明确启用了 `continuousExecution.enabled` 并需要跨轮保持目标时，才用 `codex_task_state` 登记验收条件和未完成项，完成后及时 `complete` 或 `clear`。普通问答无需登记。

进阶说明见插件根目录的 `references/cli-reference.md`、`references/events-schema.md` 和 `references/permissions-and-hooks.md`。

## Dispatch receipt and Desktop write lock

For one logical codex_start use a stable unique task_id. If the response
is uncertain, recover that same dispatch rather than picking a new ID.
When you have a full run_id, use codex_receipt to check status only. A busy
or unknown writer lock is not approval to launch again. Use the scoped
panel queue only for the verified thread or continue in Codex Desktop.
Do not edit the native lock file.
