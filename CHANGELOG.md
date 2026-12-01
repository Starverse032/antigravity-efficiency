# 变更记录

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
