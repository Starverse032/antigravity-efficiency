# 变更记录

## 5.0.0-preview.1

- **纯工具化改造（零内置提示词）**：彻底删除 `skills/`、`agents/`、`suggestedPrompts`、协作指引模板、`continuousExecution`（`Stop`/`PostToolUse` 续跑门控与 `codex_task_state`）以及 Git 推送附加说明（`push_note`）。保留纯静默 `PreToolUse` Hook，仅用于绑定当前会话 ID 与自动放行插件只读查询工具，不向模型注入任何文本。
- **跨 Harness 共享状态与项目串联**：新增共享纯标准库 SQLite 桥接层 `runner/bridge_store.py`（`~/.agent-bridge/bridge-v1.sqlite3`），按规范化工作区路径串联 Antigravity 与 Codex 会话与项目。
- **双向读取 Codex 会话**：新增只读 MCP 工具 `codex_read_session`，并增强 `codex_list_threads`（支持合并 Codex Desktop 同工作区线程）。
- **官方 Antigravity Desktop Sidecar 桥接**：新增 `sidecars/bridge/` 与 `scripts/setup_bridge.py`，通过官方 `ConversationService` 与 `agentapi` 供 Codex 原生拉起并同步 Antigravity Desktop 会话（无反代、无凭证抽取）。
- **可选 Approval Guardian 自动审批网关**：新增纯标准库三层审批模块 `scripts/runner/guardian.py` 与配置 CLI `scripts/setup_guardian.py`（默认关闭，配 Key 自动开启），在 `hooks.json` 中扩展 `run_command` 拦截（超时 `20s`）。支持 Gemini 与 OpenAI 兼容轻量 HTTP API（兼容 DeepSeek-V4.1-Flash-1214，自动关闭思考模式并在 HTTP 400 时回退），对未授权风险操作无弹窗返回大白话确认说明；补充 `tests/test_guardian.py` 单元测试与 `doctor.py` 诊断检查。

## 4.2.0-preview.4

- 修复新版 Codex Desktop 使用受管只读策略时，Antigravity 侧栏误判权限并拒绝跟进的问题。
- 只识别已验证的严格只读组合；有写入、联网或未知权限的策略仍按原有边界拒绝。
- Windows 桌面引擎实测：空闲和忙碌两种情况下，跟进消息各只执行一次。

## 4.2.0-preview.3

- Git 推送的执行前事件可附中文说明，区分普通更新、试算、带条件覆盖、删除和大范围同步。复杂语法回到人工核对，不改变原生权限，也不把说明当作推送结果。
- 侧栏仅为当前明确会话展示近期推送说明；同一工具调用不重复记录。不保存原始命令、任意分支名、remote URL 或路径。宿主没有展示说明时可用本机只读解释工具。
- 延续 preview.2 的任务回执、精确重试去重与线程写锁保护。本版本按预发布交付，实际双桌面审批体验另行验证。

## 4.2.0-preview.2

- A repeated explicit task ID returns the same registered run without starting another Codex preflight process.
- New codex_receipt is a read-only lookup for a full run ID. It returns admission and status only, without paths, prompts, thread IDs, or conversation data. No new permission override is registered.
- Direct MCP resume and the worker check for a busy or unknown native writer before starting a continuation. The existing scoped queue remains available; the plugin never modifies native lock files.

## 4.2.0-preview.1（本地预览）

- 采用低彩度深色工作台，宽屏分栏，窄栏在任务列表与详情间切换。
- 当前会话不再根据焦点或历史转录猜测。运行状态与已配置检查分开呈现。
- 不再捆绑自动加载的主 Agent 通用规则；持续执行默认关闭，保留显式配置覆盖。

## 4.1.0

- 新增 **Codex Desktop 风格 Harness 监控侧边栏**（`codex_panel` / `ui://antigravity-efficiency/monitor.html`），同时支持 Antigravity 左侧边栏 **Plugins 全宽视图**（`global`）与对话右侧 **辅助面板**（`aux_pane`）。
- **精确归属与零噪音**：默认仅显示当前 Antigravity 会话开启的 Codex 子 Agent，支持手动开关查看全部子 Agent，绝不混入其他无关 Codex Desktop 对话；通过 `SessionStart` / `PreToolUse` / `PostToolUse` 自动绑定 `conversationId`。
- **真 Harness 聊天交互**：左侧列表单行标题、溢出悬停滚动、Codex 同款小蓝点状态提示；右侧时间线右蓝气泡展示主 Agent 委派消息（支持长文本折叠）、中间默认隐藏工具过程支持点击展开/关闭、答复完成后自动隐藏推理摘要、左侧简洁平铺呈现 Codex 答复与改动文件预览，同时完整保留 Codex Desktop 双向会话同步功能。
- **按线程聚合与桌面端后续对话全量同步**：侧边栏按 Codex `thread_id` 去重合并，完整解析并同步桌面端后续轮次与排队状态，且 `codex_status` / `codex_list_threads` 同步返回桌面端最新进展与写锁状态，避免主 Agent 误判。
- **可点击链接与底部不抢锁输入框**：支持文件/网页 Markdown 链接点击跳转（含带空格尖括号路径与行号），底部新增 Codex 风格输入框（`codex_panel_send`），桌面端持锁时自动走官方 `codex queue` 排队、子 Agent 运行中走排班队列、空闲时异步接力，严格不抢锁。

## 4.0.0

- 正式命名为 **Antigravity Efficiency**（`antigravity-efficiency`），发布为 Antigravity 原生 Plugin 布局，包含 `/codex-subagent` Skill、九个 stdio MCP 工具、主 Agent 规则和生命周期 Hooks。
- 加入只读配置、精确权限提示、显式持续执行状态、插件校验器和结构化诊断。
- 保留 v3 标准库 runner、可选 SDK 和旧记录的 CLI 查询入口。停止分发旧专属协调员。

## 3.0.0

- 默认用 Codex CLI，默认回复纯文本，独立输出验收回执。
- 加入动态运行时发现、共享调度状态、任务 ID 幂等、有界等待、变更证据和分阶段取消。
- 继承用户模型与 effort。SDK、图片和自定义 Schema 验证按需加载。

## 2.2.1

- 提供 Antigravity 三级派发与验收流程、Codex 会话续接、共享并发队列与 App Server 项目映射。
