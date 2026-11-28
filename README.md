# Codex Subagent v4.0.0

Codex Subagent 是 Antigravity 原生插件。安装后可在对话中直接委派本地 Codex、检查状态和验收结果，无需经 Shell 传递任务。插件把 Skill、MCP 服务、生命周期 Hooks 和主 Agent 规则打包在一起。对其他宿主，标准库 Python runner 仍可直接使用。

## 安装与使用

需要可从客户端运行的 Python 3.10+、已认证的 Codex CLI，以及插件可写的共享状态目录。常规任务无需安装 Python 第三方包。

1. 在插件根目录运行 `python scripts/validate_plugin.py --strict .` 和 `python scripts/doctor.py`。
2. 用 `agy plugin install .` 安装本地目录，也可按工作区从 `.agents/plugins/` 加载。GitHub 方式以及升级步骤见 [宿主集成与迁移](references/host-integration.md)。
3. 在 Antigravity App 的 Customizations → Installed 启用插件，再调用 `codex_doctor` 或输入 `/codex-subagent`。委派前明确工作区、修改范围和验收条件。同步任务用 `codex_run`，后台用 `codex_start`，随后用返回的 `run_dir` 调用 `codex_wait`。
4. 在 Installed 的插件菜单禁用或卸载，CLI 对应 `agy plugin disable codex-subagent` 或 `agy plugin uninstall codex-subagent`。安装和卸载前可备份自定义配置及需要保留的记录。

原生插件面向支持 Plugins 的 Antigravity App、CLI 与 IDE。Claude Code、Codex、WorkBuddy、Cursor、Gemini CLI 等其他宿主可用 [独立 CLI](references/cli-reference.md)。默认后端为本地 CLI，模型和 effort 继承本机 Codex 配置。

## 配置与权限

- `mcp_config.json` 启动本地 stdio Python 进程。Antigravity 将服务器命名为 `codex-subagent_codex`。任务文本和验收项以结构化参数传入。
- `hooks.json` 注册工具调用前后及停止事件。PreToolUse 默认只为明确的查询提供精确权限提示。委派和 Shell 命令的辅助审批默认关闭，首次运行或请求出沙箱时可能需要 Antigravity 自己的授权。
- `codex_task_state` 仅在主 Agent 明确登记任务后保存持续执行状态。延续受次数、时长、失败与阻塞条件约束，结束后用 `complete` 或 `clear`。
- 查看 [生效配置、审批和 Hooks](references/permissions-and-hooks.md)。`codex_config` 只读。Codex Desktop 若占用同一写入线程，等 Desktop 释放后再用同一 UUID 接续。插件的共享队列只协调使用同一状态目录的 runner。

## 开发验证

```text
python -m unittest discover -s tests
python scripts/validate_plugin.py --strict .
python scripts/doctor.py
agy plugin validate --strict .
```

Python 校验器会启动一次真实的本地 MCP 握手。Antigravity loader、Desktop 权限弹窗、实际 Hooks 事件和 Codex 写锁仍应在目标版本中验收。依赖缺失时，SDK、图片和自定义 Schema 的专项测试跳过。参阅 [变更记录](CHANGELOG.md) 和 [Antigravity 插件构建文档](https://antigravity.google/docs/build-plugins)。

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
