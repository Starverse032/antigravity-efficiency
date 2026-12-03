# 宿主集成与迁移

## 安装、启用与卸载

在插件根目录运行 `agy plugin validate --strict .`，随后运行 `agy plugin install .`。也可放在目标工作区的 `.agents/plugins/antigravity-efficiency/`，仅作用于该工作区。Antigravity App 在 Customizations → Installed 管理启用、禁用和卸载。终端对应 `agy plugin enable antigravity-efficiency`、`agy plugin disable antigravity-efficiency` 和 `agy plugin uninstall antigravity-efficiency`。首次安装后可用 `agy plugin list --json` 核对版本和组件。

通过 GitHub 安装时，如果发布仓库根目录本身就是 v4 插件目录，可将 GitHub 仓库 URL 传给 `agy plugin install`。如果根目录外还有一层项目目录，先下载或克隆发布版本，进入含 `plugin.json` 的目录后按本地方式安装。操作方式见 [官方插件指南](https://antigravity.google/docs/plugins?tab=cli)。

其他宿主可保留完整源码目录，调用 `scripts/codex_run.py`，并让宿主指向 `skills/codex-subagent/SKILL.md`。复制嵌套 Skill 时还需要保留或明确指出 runner 所在路径。[协作指南](agent-collaboration-guide.md) 只供手动阅读，不作为插件规则加载。

## 从 4.1.x 升级到本地预览

等旧任务结束后备份旧插件目录，卸载旧包，再从独立目录安装预览。不要把 ZIP 直接覆盖到旧目录，单纯覆盖可能残留原先自动加载的 `rules/AGENTS.md`；不清理你自己的项目规则或共享运行数据。未明确配置持续执行的用户升级后不再续跑；用户配置已经明确写了 `continuousExecution.enabled: true` 或 `false` 的，仍按原值执行。回退时重装已备份的旧版本；检查是否希望恢复旧版默认续跑。

## 从 v2 或 v3 升级

1. 暂停旧版提交，等后台任务结束，备份旧安装和需要保留的配置。v4 复用 v3 调度库。直接从 v2 升级时，首次接单迁移旧库前会创建一致性备份；活跃 v2 ticket 会阻止迁移。
2. 用目标 v4 目录校验并安装，检查新版本在 Installed 中启用。确认 MCP 初始化后，移除旧独立 Skill、旧名 `codex-subagent` 插件目录和已废弃协调员的宿主配置入口，避免同名组件重复出现。
3. 让不同宿主使用可访问的同一个共享状态目录。插件读 `codex.stateDir`，留空时继承 `CODEX_SUBAGENT_STATE_DIR` 或用户默认目录。旧运行记录可用 CLI 按绝对目录查询。
4. 用 `list-threads --workdir DIR` 查找旧线程。显式传 `--resume UUID --lane NAME` 可为旧会话重新建立 lane。恢复旧版前先停止 v4 worker，再按需要恢复备份和旧入口。

## 可选依赖与 Desktop

`python scripts/setup_runtime.py --sdk --schema --image` 可按需安装可选依赖。使用安装输出的 Python 运行相应模式。MCP 由客户端的 `python` 启动，因此选用 SDK 时应让该 Python 能导入 SDK。CLI 默认动态发现本地运行时，`python scripts/setup_runtime.py --local-cli` 可恢复自动发现。

Desktop 可能按工作目录归组保存的线程，侧栏位置需在实际界面核对。共享队列无法预先确认 Desktop 锁，发生 `thread_busy` 后应释放 Desktop 写入占用，再续接原 UUID。旧会话项目参数仍可作为可选 SDK 兼容模式使用。
