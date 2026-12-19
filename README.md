<p align="center">
  <img src="assets/logo.svg" width="72" height="72" alt="Antigravity Efficiency Logo" />
</p>

# Antigravity Efficiency

**面向 Google Antigravity 的纯工具双向多 Agent 桥接插件**：Antigravity 可直接调用本机 Codex 作为子 Agent、读取 Codex 会话与工作区记录并在监控侧边栏实时管理；同时通过官方 Plugin Sidecar（`ConversationService` + `agentapi`）让 Codex 也能原生调用并同步会话到 Antigravity Desktop。**不内置任何提示词、Skill、Rule 或行为干预 Hook。**

![Version](https://img.shields.io/badge/version-v5.0.0--preview.1-blue)
![Python](https://img.shields.io/badge/Python-3.10%2B-green)
![Dependencies](https://img.shields.io/badge/%E4%BE%9D%E8%B5%96-%E7%BA%AF%E6%A0%87%E5%87%86%E5%BA%93-brightgreen)
![Host](https://img.shields.io/badge/Host-Antigravity%20Native%20Plugin-orange)

---

## 核心特性

1. **纯工具零干扰（Zero Prompt Steering）**
   - 已移除所有内置 `skills/`、`rules/`、`suggestedPrompts`、委派模板、持续续跑 `Stop` Hook 与 Git 推送附加提示。
   - 仅保留静默 `PreToolUse` Hook：无文本输出、零模型上下文注入，仅用于当前窗口会话绑定与本插件只读查询工具的免弹窗放行。
2. **Antigravity → Codex 子 Agent 与会话读取**
   - 通过纯标准库 stdio MCP 服务（`antigravity-efficiency_codex`）提供 `codex_run`、`codex_start`、`codex_wait`、`codex_status`、`codex_cancel`、`codex_receipt`、`codex_list_threads`（支持合并 Codex Desktop 线程）与 `codex_read_session`（只读读取 Codex 子 Agent 或 Desktop 会话记录）。
   - 默认通过纯标准库 `app_server` 后端（`codex app-server --stdio`）创建交互式会话（`source: "vscode"`），新开的子 Agent 会话原生实时同步显示在 Codex Desktop 左侧列表中；同时保留 `cli`（`codex exec`）与 `sdk` 后端可选。
   - 内置 `codex_panel`（`ui://antigravity-efficiency/monitor.html`）实时监控侧边栏与桌面端队列跟进。
3. **Codex → Antigravity Desktop 原生官方 Sidecar 桥接**
   - 内置符合官方文档的 Plugin Sidecar（`sidecars/bridge/sidecar.json`），由 Antigravity Desktop App 自身托管启动，直接调用官方 `product.v1.ConversationService` 与 `agentapi`。
   - **无反代、无凭证抽取、无外网监听**：新建会话直接进入 Antigravity Desktop 对应项目列表，并与 `~/.agent-bridge/bridge-v1.sqlite3` 共享工作区映射。
4. **可选 Approval Guardian（三层自动审批 + 大白话对话确认）**
   - 默认关闭（`guardian.enabled: false`），通过 `scripts/setup_guardian.py` 按需开启；在 `PreToolUse` Hook 中实现 **Layer 0 硬红线** + **Layer 1 确定性快路径与会话缓存** + **Layer 2 轻量 HTTP 模型评审**（支持 DeepSeek / OpenAI 兼容 / Gemini，纯标准库实现，发送前自动脱敏）。
   - 未获授权的风险操作不弹命令行审批框，而是返回三段式中文大白话说明（准备做什么 / 影响与是否可逆 / 同意后如何执行），等你回复同意后下一轮自动放行。

---

## MCP 工具一览

| 工具名 | 用途 | 只读 |
|---|---|---|
| `codex_run` | 同步执行 Codex 任务并返回结果回执 | 否 |
| `codex_start` | 后台启动 Codex 任务并返回运行句柄 | 否 |
| `codex_wait` | 有界等待后台 Codex 任务 | 是 |
| `codex_status` | 查询指定 `run_dir` 的运行状态与进度 | 是 |
| `codex_receipt` | 按 `run_id` 查询接单与状态 | 是 |
| `codex_cancel` | 请求取消运行中的 Codex 任务 | 否 |
| `codex_list_threads` | 列出工作区内的 Codex 子 Agent 与桌面端线程 | 是 |
| `codex_read_session` | 只读读取 Codex 子 Agent 或 Codex Desktop 会话轮次与改动文件 | 是 |
| `codex_panel` | 打开 Codex 子 Agent 实时监控侧边栏 | 是 |
| `codex_doctor` | 检查插件配置、Bridge Sidecar 与本地 Codex CLI | 是 |
| `codex_config` | 只读查询当前生效配置 | 是 |
| `codex_panel_data` | 面板 UI 轮询接口（对模型隐藏） | 是 |
| `codex_panel_send` | 面板 UI 跟进发送接口（对模型隐藏） | 否 |

---

## 安装与启用官方 Sidecar

### 1. 安装插件

```bash
agy plugin install https://github.com/Starverse032/antigravity-efficiency.git
agy plugin enable antigravity-efficiency
```

### 2. 启用 Codex → Antigravity Desktop 同步 Sidecar

Antigravity 官方规定 Sidecar 需要在 `~/.gemini/config/config.json` 中显式启用：

```bash
python scripts/setup_bridge.py --enable
```

也可查看状态或停用：

```bash
python scripts/setup_bridge.py --status
python scripts/setup_bridge.py --disable
```

配合 [Codex Enhanced v3](https://github.com/Starverse032/codex-enhanced) 使用即可实现 Codex 与 Antigravity 的完整双向子 Agent 调用、工作区项目串联、会话互读与双端桌面实时同步。

### 3. 可选：启用 Approval Guardian 自动审批

配置轻量模型 API Key 会自动写入 `enabled: true` 并完成连通性自检（在桌面端配合 `Turbo` 模式可彻底消除常规命令行与 `.gemini/` 弹窗）：

```bash
# DeepSeek-V4.1-Flash-1214（官方 API）
python scripts/setup_guardian.py --config-path "<PLUGIN_DATA>/config.json" --provider openai --base-url "https://api.deepseek.com" --model deepseek-flash --api-key "YOUR_KEY" --test

# Gemini
python scripts/setup_guardian.py --config-path "<PLUGIN_DATA>/config.json" --provider gemini --model gemini-2.5-flash-lite --api-key "YOUR_KEY" --test

# 查看状态 / 审计记录 / 清空缓存
python scripts/setup_guardian.py --config-path "<PLUGIN_DATA>/config.json" --status
python scripts/setup_guardian.py --config-path "<PLUGIN_DATA>/config.json" --audit 20
python scripts/setup_guardian.py --config-path "<PLUGIN_DATA>/config.json" --clear-cache
```

---

## 开发与校验

```bash
python scripts/validate_plugin.py --strict .
node tests/test_panel_selection.cjs
python -m unittest discover -s tests
python scripts/doctor.py
```
