# Changelog

本文件记录 deploy-hub 的所有对外变更。格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，
版本号遵循 [语义化版本](https://semver.org/lang/zh-CN/)。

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
