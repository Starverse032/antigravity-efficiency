# CLI 与 MCP 接口

在插件根目录执行 `python scripts/codex_run.py COMMAND`，也可从其他目录使用脚本的绝对路径。Antigravity 优先使用对应 MCP 工具。

| CLI | MCP | 用途 |
|---|---|---|
| `run --workdir DIR --task-file FILE` | `codex_run` | 同步执行并返回终态回执 |
| `start --workdir DIR --task-file FILE` | `codex_start` | 持久化任务并返回接单回执 |
| `wait RUN_DIR [--timeout N]` | `codex_wait` | 有界等待，MCP 默认 60 秒，上限 300 秒 |
| `status RUN_DIR` | `codex_status` | 查询状态和最新进度 |
| `cancel RUN_DIR` | `codex_cancel` | 请求取消，通过 wait 或 status 确认结果 |
| `list-threads [--workdir DIR] [--limit N]` | `codex_list_threads` | 列出已登记线程，缺少锁证据时标为 unknown |
| `prune [--dry-run] [--older-than-days N]` | — | 查看或清理符合条件的旧记录 |

CLI 从 stdout 输出 JSON，阶段提示写到 stderr。MCP 返回 JSON 文本，支持结构化输出的协议版本另附 `structuredContent`。MCP 的状态、等待和取消使用当前调度目录下接单返回的 `run_dir`。旧路径由 CLI 查询。

- CLI 用 `--task`、`--task-file` 或 `--task-spec` 传任务。用 `--task-file -` 读 UTF-8 stdin。MCP 直接传 `task`、`checks` 与 `required_files`。
- 显式传 `--resume UUID` 续接指定线程，或用 `--workdir DIR --lane NAME` 复用分工。同一次提交重试复用 `--task-id`，后续任务使用新 ID。
- `--state-dir` 优先于 `CODEX_SUBAGENT_STATE_DIR` 和默认目录 `~/.codex-subagent`。`--run-root` 与 `--run-dir` 仅覆盖此任务的记录位置。`--queue-timeout` 限制排队，提交时 `--timeout` 限制执行和验收预算。
- `--backend cli|sdk` 默认 CLI。CLI 可用 `--model`、`--effort`、`--preset` 覆盖运行偏好。`--codex-path` 选择原生可执行文件。`--sandbox` 默认 workspace-write，CLI 的审批策略默认 never。重复 `--add-dir DIR` 额外授权目录，范围与 workspace-write 策略一致。
- `--dry-run` 只打印计划。`--ephemeral` 不保留线程。可选 Schema 和生图见 [任务规格](events-schema.md) 和 [图像生成](image-pipeline.md)。`codex_doctor`、`codex_config`、`codex_task_state`、`codex_panel` 见 [权限与 Hooks](permissions-and-hooks.md)。
