<p align="center">
  <img src="assets/logo.svg" width="72" height="72" alt="Antigravity Efficiency Logo" />
</p>

# Antigravity Efficiency

**面向 Google Antigravity 的原生多 Agent 协作与执行增强插件**：让主 Agent（Gemini）在对话中直接通过结构化 MCP 工具委派本机 Codex CLI、跟踪状态并验收交付，同时优化频繁审批弹窗、任务提前中断与上下文浪费问题。

![Version](https://img.shields.io/badge/version-v4.1.0-blue)
![Python](https://img.shields.io/badge/Python-3.10%2B-green)
![Dependencies](https://img.shields.io/badge/%E4%BE%9D%E8%B5%96-%E7%BA%AF%E6%A0%87%E5%87%86%E5%BA%93-brightgreen)
![Host](https://img.shields.io/badge/Host-Antigravity%20Native%20Plugin-orange)

---

## 它能做什么（核心亮点）

1. **原生 MCP 多 Agent 协作与 Harness 监控侧边栏**
   通过纯标准库 stdio MCP 服务（服务器名 `antigravity-efficiency_codex`），既可同步/后台委派本机 Codex，又内置 **Codex Desktop 风格监控侧边栏**（支持 Antigravity **左侧边栏** 与 **对话右侧边栏**）：默认仅展示当前 Antigravity 会话开启的子 Agent（可手动切换显示全部子 Agent，不混入无关桌面端会话），单行标题悬停平滑滚动，以同款小蓝点指示任务状态，主面板右侧蓝气泡显示委派消息、中间默认折叠工具过程、左侧对齐展示 Codex 答复，同时完整保留 Codex Desktop 双向会话同步功能。
2. **零额外 API Key，复用本机 Codex 配置**
   自动发现本地 Codex CLI，直接继承你已有的登录态、默认模型与推理强度（effort），无需单独申请 API Key 或重复付费。
3. **多任务并发与会话续接**
   内置共享调度队列（默认最多 10 路并行）、按 `lane` 分工、通过 `resume` UUID 续接既有线程、有界等待、分阶段取消及文件改动验收回执。
4. **确定性审批辅助（`PreToolUse` Hook）**
   默认自动放行插件内只读查询工具（如 `codex_wait`、`codex_status`、`codex_doctor`、`codex_config`），减少无意义弹窗；可选为可信工作区的安全只读/测试命令开启辅助放行，未知命令、复合语法、出沙箱或敏感操作自动退回 Antigravity 原生权限系统。
5. **轻量持续执行保护（`PostToolUse` + `Stop` Hook）**
   通过 `codex_task_state` 显式登记复杂任务的目标与验收条件，防止主 Agent 在仍有未完成项或后台子任务未验收时提前停止，并受最大续跑次数、时长和连续失败次数上限约束。
6. **开箱即用的主 Agent 协作规则**
   `rules/AGENTS.md` 随插件启用自动加载，规范主 Agent 合理分解任务、合并关联操作、独立复核 Codex 改动并对最终交付负责。
7. **向后兼容独立 CLI**
   除 Antigravity 原生插件外，仍保留 `scripts/codex_run.py` 供 Claude Code、Cursor、WorkBuddy、Gemini CLI 等其他宿主直接使用。

---

## 插件包含的组件

| 组件路径 | 类型 | 作用 |
|---|---|---|
| `plugin.json` | Manifest | Antigravity 原生插件清单与元数据 |
| `mcp_config.json` | MCP Server | 启动纯标准库 stdio MCP 服务（`scripts/mcp_server.py`） |
| `hooks.json` | Lifecycle Hooks | 注册 `PreToolUse`、`PostToolUse`、`Stop` 事件处理 |
| `rules/AGENTS.md` | Agent Rules | 主 Agent 协作、调度与验收规范（启用即生效） |
| `skills/codex-subagent/SKILL.md` | Skill | `/codex-subagent` 触发与双端委派操作指引 |
| `config/plugin.defaults.json` | Defaults | 开箱即用的默认策略与并发/安全配置 |
| `scripts/codex_run.py` | Standalone CLI | 供其他宿主或终端直接调用的通用 runner |

---

## 环境要求

- **宿主**：Google Antigravity（桌面端 / CLI / IDE，支持原生 Plugins）
- **Python**：3.10 及以上（仅使用标准库，常规运行无需 `pip install`）
- **Codex CLI**：本机已安装并完成登录认证（可执行 `codex --version` 检查）

---

## 安装指南

### 方式 1（推荐）：通过 Antigravity CLI 从 GitHub 安装

```bash
agy plugin install https://github.com/Starverse032/antigravity-efficiency.git
agy plugin enable antigravity-efficiency
```

### 方式 2：从 GitHub Release 下载安装包（免 Git）

1. 前往 [Releases 页面](https://github.com/Starverse032/antigravity-efficiency/releases/latest) 下载 `antigravity-efficiency-v4.1.0.zip`（可选下载 `SHA256SUMS.txt` 校验完整性）并解压。
2. 运行 `agy plugin install <解压目录>`；或直接将解压后的文件夹放到 Antigravity 用户插件目录：
   - **Windows**：`%USERPROFILE%\.gemini\config\plugins\antigravity-efficiency`
   - **macOS / Linux**：`~/.gemini/config/plugins/antigravity-efficiency`
3. 打开 Antigravity Desktop → **Customizations → Installed**，找到 **Antigravity Efficiency** 并启用。

### 方式 3：本地克隆安装（适合二次开发）

```bash
git clone https://github.com/Starverse032/antigravity-efficiency.git
cd antigravity-efficiency
python scripts/validate_plugin.py --strict .
python scripts/doctor.py
agy plugin install .
```

### 方式 4：仅对单个项目启用（工作区级安装）

将插件目录复制到目标仓库的 `.agents/plugins/antigravity-efficiency/`，即可仅在该工作区内生效。

### 从 v2 / v3 旧版或旧名插件升级

1. 暂停旧版任务提交并等待后台任务结束，备份旧目录与自定义配置。
2. 按上述方式安装并启用 **Antigravity Efficiency**，运行 `codex_doctor` 确认 MCP 初始化正常。
3. 移除旧独立 Skill（如 `~/.gemini/config/skills/codex-subagent`）、旧名插件目录（`~/.gemini/config/plugins/codex-subagent`）及旧协调员文件，避免同名组件重复加载冲突。详参 [宿主集成与迁移](references/host-integration.md)。

### 禁用与卸载

- **图形界面**：在 Antigravity Desktop 的 **Customizations → Installed** 中点击禁用或卸载。
- **命令行**：`agy plugin disable antigravity-efficiency` 或 `agy plugin uninstall antigravity-efficiency`。

---

## 快速上手

### 1. 安装后自检

在对话中让主 Agent 执行 `codex_doctor`，或在插件根目录终端运行：

```bash
python scripts/doctor.py
```

### 2. 打开 Codex 实时监控侧边栏

在 Antigravity App（`v2.34.0+`）中有三种入口打开监控侧边栏：
- **左侧边栏全宽页面**：点击左侧边栏 **Plugins → Codex 监控**。
- **对话右侧辅助面板**：在对话右上角 **Overview → Plugins**、右侧栏 **`+`** 或 **更多 (`⋯`) → Plugins** 打开 **Codex 监控**。
- **对话内调用**：让主 Agent 执行 `codex_panel`（默认仅展示当前 Antigravity 会话开出的子 Agent；可点击侧栏开关手动切换为「显示全部子 Agent」）。

### 3. 常见用法示例

- **同步复杂排查或核心实现**：
  > 「调用 Codex 分析 `src/auth/` 的鉴权竞态问题并给出修复，要求跑通单元测试。」
- **后台多模块并行开发**：
  > 「用 Codex 后台并行改造 `api` 和 `worker` 两个模块（按独立 `lane` 派发），完成后汇总验证结果。」
- **只读代码审查**：
  > 「让 Codex 以 `read-only` 沙箱审查本次重构 diff，只输出高风险漏洞与回归点。」
- **显式启动持续执行护航**：
  > 「`/codex-subagent` 用 `codex_task_state` 登记重构目标和验收条件，分阶段委派 Codex 完成并确保全量测试通过后再结束。」

### 4. MCP 工具一览

| 工具名 | 用途 | 只读 |
|---|---|---|
| `codex_panel` | 打开 **Codex 实时监控侧边栏**（左栏 Plugins 全宽 + 对话右侧辅助栏），实时聚合运行态与桌面端同步会话 | 是 |
| `codex_run` | 同步执行 Codex 任务，直接返回终态验收回执 | 否 |
| `codex_start` | 后台派发 Codex 任务，立即返回 `run_dir` 接单回执 | 否 |
| `codex_wait` | 有界等待后台任务完成（默认 60s，上限 300s；超时后任务继续运行） | 是 |
| `codex_status` | 查询指定 `run_dir` 的运行状态与最新进度 | 是 |
| `codex_cancel` | 请求取消指定运行并保留已产生的进度与日志 | 否 |
| `codex_list_threads` | 列出共享状态目录中已登记的 Codex 线程 | 是 |
| `codex_doctor` | 检查插件配置、Python 环境、监控面板与本地 Codex CLI 可用性 | 是 |
| `codex_task_state` | 显式登记、更新、完成或清理当前会话的持续执行状态 | 否 |
| `codex_config` | 只读查询当前生效的插件配置与共享状态目录路径 | 是 |
| `codex_panel_data` | 供监控面板 UI 自动轮询与加载会话详情（在支持的宿主中对模型隐藏） | 是 |

---

## 自定义配置（可选，默认开箱即用）

常规场景无需额外配置。如需调整默认沙箱、工作区自动审批或持续执行上限，插件按以下优先级读取覆盖文件（缺失字段自动与 [默认配置](config/plugin.defaults.json) 深度合并）：

1. 环境变量 `CODEX_SUBAGENT_PLUGIN_CONFIG` 指定的路径
2. `$PLUGIN_DATA/config.json`
3. `~/.codex-subagent/plugin-config.json`

### 可选配置示例（开启可信工作区安全命令辅助）

```json
{
  "codex": {
    "defaultBackend": "cli",
    "defaultSandbox": "workspace-write",
    "defaultTimeoutSeconds": null,
    "maxParallelLanes": 10,
    "stateDir": ""
  },
  "approvalAssist": {
    "enabled": true,
    "autoApproveReadOnlyPluginTools": true,
    "autoApproveCodexDelegation": false,
    "autoApproveSafeCommands": true,
    "trustedWorkspaces": [
      "C:/Projects/my-trusted-repo"
    ],
    "allowedCommandPrefixes": [
      "git status",
      "git diff",
      "git log",
      "python -m unittest",
      "pytest",
      "npm test"
    ]
  },
  "continuousExecution": {
    "enabled": true,
    "maxContinuations": 3,
    "maxDurationMinutes": 45,
    "maxConsecutiveFailures": 3
  },
  "logging": {
    "level": "info",
    "redactSensitive": true
  }
}
```

> **安全边界**：默认策略适度保守。只有当 `trustedWorkspaces` 显式包含目标工作区，且命令匹配完整词前缀、未出沙箱且不含复合 Shell 语法时，命令辅助才会提示放行；未知命令、敏感文件与配置异常一律自动退回 Antigravity 原生审批。详参 [权限与 Hooks](references/permissions-and-hooks.md)。

---

## 其他宿主（独立 CLI）

在 Claude Code、Cursor、WorkBuddy、Gemini CLI 等不加载 Antigravity 原生插件的环境中，可直接调用 `scripts/codex_run.py`（详情见 [CLI 与 MCP 接口](references/cli-reference.md)）：

```bash
# 同步执行
python scripts/codex_run.py run --workdir /path/to/repo --task "排查并修复登录超时问题"

# 后台启动并有界等待
python scripts/codex_run.py start --workdir /path/to/repo --lane backend --task "实现分页接口"
python scripts/codex_run.py wait <run_dir> --timeout 120

# 查看历史线程
python scripts/codex_run.py list-threads --workdir /path/to/repo
```

---

## 目录结构与开发验证

```text
antigravity-efficiency/
├── plugin.json                    # Antigravity 插件清单
├── mcp_config.json                # stdio MCP 服务定义
├── hooks.json                     # PreToolUse / PostToolUse / Stop Hooks
├── assets/
│   ├── logo.svg                   # 插件图标
│   └── panel.html                 # MCP App 实时监控面板
├── config/plugin.defaults.json    # 默认配置
├── rules/AGENTS.md                # 主 Agent 协作规则
├── skills/codex-subagent/SKILL.md # /codex-subagent Skill
├── scripts/
│   ├── mcp_server.py              # 标准库 MCP 服务端
│   ├── plugin_hooks.py            # Hook 分发入口
│   ├── doctor.py                  # 环境与配置诊断
│   ├── validate_plugin.py         # 严格插件校验器
│   ├── codex_run.py               # 独立 CLI 入口
│   └── runner/                    # 调度、策略、配置与持续状态核心模块
├── references/                    # CLI、宿主迁移、权限与 Hooks 专题文档
└── tests/                         # 单元测试套件
```

### 开发与校验命令

```bash
python -m unittest discover -s tests
python scripts/validate_plugin.py --strict .
python scripts/doctor.py
agy plugin validate --strict .
```

- `validate_plugin.py --strict .` 会实际拉起本地 MCP 进程并完成 `initialize` 与 `tools/list` 握手校验。
- 若未安装可选依赖（SDK、图片或自定义 Schema），相关专项测试会自动跳过。
- 更多细节请参阅 [变更记录](CHANGELOG.md)、[宿主集成与迁移](references/host-integration.md)、[权限与 Hooks](references/permissions-and-hooks.md) 与 [CLI 与 MCP 接口](references/cli-reference.md)。

---

## Contributors

<table>
  <tr>
    <td align="center">
      <a href="https://github.com/Starverse032">
        <img src="https://avatars.githubusercontent.com/u/337628395?v=4&s=128" width="80" height="80" alt="Starverse032" /><br />
        <sub><b>Starverse032</b></sub>
      </a><br />
      <sub>作者与维护者</sub>
    </td>
    <td align="center">
      <a href="https://github.com/apps/gemini-code-assist">
        <img src="https://avatars.githubusercontent.com/in/956858?v=4&s=128" width="80" height="80" alt="Gemini Code Assist" /><br />
        <sub><b>Gemini Code Assist</b></sub>
      </a><br />
      <sub>架构设计、审计与验收</sub>
    </td>
    <td align="center">
      <a href="https://github.com/codex">
        <img src="https://avatars.githubusercontent.com/u/267193182?v=4&s=128" width="80" height="80" alt="Codex" /><br />
        <sub><b>Codex</b></sub>
      </a><br />
      <sub>核心重构与实现</sub>
    </td>
  </tr>
</table>
