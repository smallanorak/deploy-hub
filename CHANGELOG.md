# Changelog

本文件记录 deploy-hub 的所有对外变更。格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，
版本号遵循 [语义化版本](https://semver.org/lang/zh-CN/)。当前版本以 `app/__init__.py` 的 `__version__` 为准，
`/api/meta` 与 `/healthz` 返回的就是它。

## [0.3.0] - 2026-12-26

### Added

- 发布队列可见可撤：顶栏「排队 N」展开队列明细（第几位、服务、分支、触发人、已等秒数），排队中可直接撤销；同服务同分支同 commit 自动去重。
- 并行发布：`server.max_parallel` 配并发额度，服务级 `weight` 占额度，重构建服务之间不会同时跑；顶栏显示「发布中 N 个」。
- 发布前变更预览：弹窗算出「N 个提交 · 改 M 个文件 (+a/-b)」，展开为提交列表与文件彩色 chip，取不到就说明原因、不挡发布。
- 近 7 天指标：`GET /api/metrics?days=7` 给整体与按服务的次数、失败数、成功率、P50/P95，成功率低于 90% 标红。
- 批量发布：勾选多张卡片逐个入队，单个失败不影响其它服务，结束后汇总。
- 命令面板（Ctrl/⌘+K）：搜服务直接打开发布弹窗，也能执行刷新、只看有更新、打开指标/历史/审计。
- 多通知渠道与自检：飞书 / 钉钉 / 企微 / Slack / 通用 JSON 逐条独立发送，支持加签；「通知自检」逐渠道显示送达与失败原因。
- 身份与审计：`viewer` / `operator` / `admin` 三档令牌，发布、取消、回滚、配置变更、webhook 全部落审计表，令牌爆破按 IP 限流。
- 运维自保：磁盘水位（`degraded` / 507 拒绝发布）、内存提示、单实例锁、重启后残留 `running` 自动标失败、命令硬超时。
- SSE 断线重连带 `offset` 只补新行，仍失败降级为轮询补拉。

### Changed

- 版本号收敛为单一来源（`app/__init__.py`）。

## [0.2.0] - 2026-12-13（内部迭代，未单独对外发版）

### Added

- 版本与回滚入口：卡片增加「版本」，可从历史成功版本直接重发（跳过 checkout/build），当前版本先另存 `*.pre-rollback.*`。
- 发布历史按天分组（今天 / 昨天 / MM-DD），组头带条数与失败数；工具栏支持关键字搜、仅看失败、今天 / 近 7 天、状态与服务筛选。
- 详情抽屉统一「步骤 / 日志」两个页签，历史日志与实时面板同一套分阶段着色。
- 移动端：≤640px 顶栏折叠为品牌 + 引擎状态 + 菜单，历史表变成一行一张卡，320px 起筛选工具栏自动换行。
- 设计令牌与可访问性：颜色、字号、间距、状态色收进 `web/style.css` 的 `:root`，状态色满足 WCAG AA 4.5:1。

## [0.1.0] - 2026-12-18

首个对外版本。

### Added

- 三种部署形态：`jar`（systemd / nohup 裸跑）、`docker`（docker compose）、`static`（静态文件同步到 web_root）。
- 服务配置化：git 地址与分支、构建命令、产物路径、部署形态、端口、保留份数、健康检查全部在 `config/services.yaml` 声明。
- 流水线：checkout → preflight → build → deploy → healthcheck →（rollback）→ cleanup，默认单任务串行执行。
- 自动发布：按服务开启后，GitHub / Gitee / GitLab / 通用 webhook 推到指定分支即自动入队，各家用各自的签名头。
- 服务面板：显示线上当前版本、最近一次发布结果与相对时间、本次耗时与近 5 次成功发布中位数对比。
- 失败自动回滚与手动回滚：健康检查不通过时用 `app.jar.bak.*` 还原重启，回滚结果单独记一条 `rollback` 步骤。
- 版本轮转：jar / static 按目录保留最近 N 份，`app.jar.bak.*` 与 `app.jar.pre-rollback.*` 按 `keep` 清理。
- 发布记录：SQLite 存发布主表与步骤表，日志全文落 `data/logs/<id>.log`，历史列表按 20 条分页。
- 日志经 SSE 实时回显。
