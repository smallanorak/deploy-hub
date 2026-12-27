# deploy-hub 需求梳理与优化 Backlog

> 日期：2026-12-27　依据：本地代码（`app/`、`web/`、`tests/`）、`docs/` 既有计划文档、线上配置现状核对。
> 性质：现状缺口分析 + 需求条目，不含代码改动；后续按七阶段闸门链路推进，本文件对应 S1 结论与 S2 需求雏形。

## 1. 结论先行

流水线本身已较扎实（预检、原子落包、健康检查自动回滚、队列并行、三形态回滚、身份审计、变更预览），线上 12 个条目已在运行（5 个 jar + 7 个静态）。本轮核实后缺口集中在三块：**线上存活状态看不到、大日志排查靠前端、GitHub 主源无镜像兜底导致拉取抖动失败**；其余为规模化后才需要的能力，按优先级后置。

## 2. 已具备能力（代码事实，不重复建设）

- 三种部署形态：jar（systemd/nohup）、docker compose、static（copy/symlink 原子切换）。
- 流水线：checkout → preflight → build → deploy → healthcheck →（rollback）→ cleanup；任一段失败即终止。
- 队列与并行：`max_parallel` + 服务级 `weight` 占槽位，同一服务同一时间只跑一个；排队可见、可撤销、同服务同 commit 去重。
- 触发：界面/API 手动 + GitHub/Gitee/GitLab/generic webhook（签名、分支 glob、路径过滤、IP 白名单、去重）。
- 回滚：健康检查失败自动回滚；可从保留版本手动重发（跳过 build）；三形态单测覆盖。
- 身份与审计：viewer/operator/admin 三档令牌，发布/取消/回滚/配置变更/webhook 落审计，失败按 IP 限流。
- 通知：飞书/钉钉/企微/Slack/generic 逐条独立发送，支持加签，带自检接口。
- 可观测：SSE 实时日志（阶段着色、关键字前端筛选、断线 offset 续传）、近 7 天成功率与 P50/P95、概览条同步状态（ahead/behind）。
- 配置化：服务 YAML 在线增删改、备份原子写、热重载；git 主源 + `mirror_url` 镜像回退；版本号单一来源 `app/__init__.py`。

## 3. 缺口分析

### 3.1 产品能力缺口

| 编号 | 现状问题（代码/文档依据） | 影响 |
|---|---|---|
| N1 | 卡片只反映"最近一次发布结果"，无接口聚合线上进程当前存活状态（端口 LISTEN / systemd active / 最近健康检查）；`/api/services` 无健康状态字段，也无 `/api/services/health` 聚合探测接口 | 服务发完就离线，进程挂了要人工点进去才发现；"该不该现在看"缺第一手信号 |
| N2 | `/api/deploys/{id}/log` 只有 `offset` 增量，无后端 `grep`/阶段/`tail` 参数；大日志虽截断 5000 行，但全量回到前端后本地过滤（`main.py:706`） | 服务多、日志长时浏览器渲染与排查成本高，弱网更明显 |
| N4 | workdir 内可再生依赖目录（如 `node_modules`）不跨发布复用，配置无 `cache_dirs`/缓存失效字段（`settings.py`、`runner.py`） | 单机磁盘与构建时长双高，重构建服务排队更久 |
| N8 | 服务无 `environment` 字段，不能区分 dev/staging/prod，列表与历史无法按环境过滤 | 服务增多后环境混在一起，误发布风险上升 |
| N9 | `group` 目前仅前端分组显示，无"按组顺序发布、任一失败即停"的编排能力 | 有前后端依赖关系的服务只能逐个手动发 |
| N10 | 无服务级定时发布（cron）入口与调度 | 夜间定时构建/发布需人工触发 |
| N11 | 角色为全局 viewer/operator/admin，无服务粒度授权 | 多人协同时不能按服务分权 |
| N12 | 指标只有 7 天成功率/P50/P95，缺近 30 次耗时、产物大小趋势 | 退化变慢、包变大只能靠印象判断 |

### 3.2 接入覆盖与产物链路（线上已核实）

线上共 12 个条目：jar 5 个（lite-erp、faq-platform、xiushenji-server、tcm-clinic、reading-platform，systemd 全部 active），静态 7 个（xiushenji-h5、liteerp-web、tcm-clinic-web、faq-console、tcm-clinic-miniprogram、reading-admin、reading-app）。此前规划的 faq 前端、tcm 前后端、读书网前后端均已接入，接入覆盖已基本闭环，原"待接入"判断作废。

| 编号 | 现状问题 | 影响 |
|---|---|---|
| N3 | `tcm-clinic-miniprogram` 为归档占位条目：`web_root` 为空、`build.skip: true`、无产物，版本归档后上传微信仍走开发者工具/CI，平台不产生实际发布 | 卡片墙混入不产生产物的占位条目，干扰排查与计数 |
| N3b | 4 个静态前端（liteerp-web、tcm-clinic-web、faq-console、reading-admin）每次发布都 `npm ci` + `vite build`，5 个 jar 每次全量 Maven 打包；产物路径与 `static.source_dir` 已逐一核对自洽（faq-console 的 vite `outDir` 即后端静态目录） | 全量构建耗时与磁盘占用高，与 N4 构建缓存直接相关 |

### 3.3 工程质量与交互打磨

| 编号 | 现状问题 | 影响 |
|---|---|---|
| N5 | 取消发布、回滚仍用浏览器原生 `confirm()`，与页面自定义弹窗风格不一致（`docs/20.4` 记录） | 交互观感割裂，移动端原生弹窗体验差 |
| N6 | Playwright 三内核 × 视口 × 设备矩阵尚未固化为 `tests/ui_matrix.py` 纳入提交前自检（`docs/20.4` 记录） | 前端回归靠手动跑，改动后易漏兼容 |
| N7 | 移动端历史列表弱网下白屏等待，缺加载更多骨架屏 | 弱网体验差，误以为页面卡死 |

## 4. 需求条目（按优先级）

### P0 — 直接影响日常使用与排障，成本低收益高

**N0 GitHub 主源镜像兜底（已落地 2026-12-27）**
- 背景：线上 4 个 GitHub 主源条目里，xiushenji-server 已配 Gitee 镜像；reading-platform、reading-admin、reading-app 未配 `mirror_url`。近 60 条历史中 reading-platform 已有 4 次"拉取分支 main 失败：网络不可达或仓库不可访问"，均为 GitHub 连通抖动，无镜像回退直接判失败；reading-admin、reading-app 同属风险面。
- 已落地：三个服务已补 `mirror_url`（Gitee 对应仓）+ `allow_mirror_fallback: true`，reload 后进程内解析确认；两个 Gitee 镜像仓 main 与 GitHub 同 sha。
- 备注：纯配置修复，未改代码；Gitee 主源条目兜底镜像优先级低，暂不处理。

**N1 服务健康总览（已上线 0.3.1）**
- 需求：新增聚合探测，给出每个服务当前健康状态（Healthy / Degraded / Unknown）；探测项含端口 LISTEN、systemd 单元 active、最近一次健康检查结果；卡片右上角状态点，与"最近发布结果"区分开。
- 落地：`app/health.py` 探测与缓存；`/api/services` 并入 `health` 字段；卡片状态点 + 概览条"异常"计数与筛选；10 条单测覆盖探测归类、单元判定、缓存与接口字段，全量 186 单测通过。线上 12 条目复核：11 healthy、1 unknown（归档占位）、0 degraded。

**N2 日志后端过滤**
- 需求：`/log` 与 SSE 回放支持后端关键字 `grep`、阶段过滤、`tail=N`；命中计数与截断提示由后端返回。
- 验收要点：
  - 参数缺失时行为与现状一致（全量尾部）；
  - 大日志不把整文件读进内存；前端保留现有前端筛选作为补充；
  - 补单测：grep 命中/无命中、阶段过滤、tail 截断。
- 落地：`app/main.py` 新增 `_filter_log_lines`，`/log` 与 `/stream` 回放接入 `q`/`stage`/`errors`/`tail` 与 `X-Log-Matched`；12 条单测覆盖命中、阶段、错误、tail、非法参数与接口函数级回归，全量 198 单测通过。

**N3 归档占位条目清理与产物口径复核**
- 需求：对 `tcm-clinic-miniprogram` 这类不产生产物的归档占位条目做明确处理——要么从平台清单下线（保留仓库与版本记录），要么在卡片上标注"归档·不发布"且不参与在线状态与计数；其余静态条目复核 `build.command` 与 `static.source_dir` 产物目录一致（线上已核对自洽，后续新增静态服务按此校验）。
- 验收要点：占位条目不误导发布与计数；新增静态服务接入时有产物路径校验规则。
- 落地：新增可选 `archived` 布尔字段；归档条目探测归 `archived` 态、不进异常计数，发布/回滚 409、webhook 返回 ignored 不入队；非归档 static 强制校验 `web_root`，归档条目放宽；前端灰显带「归档·不发布」徽章、隐藏发布按钮与勾选框、可检索并保留版本/配置查看。15 条台账用例全部通过，全量 206 单测通过（1 skip）。
- 线上复核（0.3.3）：进程已加载新版本；清单中 `tcm-clinic-miniprogram` 为 `archived=true`、健康态 `archived`（归档·不发布），其余 11 条探测正常；deploy/rollback 返回 409、webhook 返回 ignored(200)；线上前端静态文件含归档徽章与判定。遗留观察项：summary 版本落后概览仍对归档条目做 git 远端查询并计入 behind 分档，后续可评估是否在该视图一并排除。

### P1 — 稳定性与体验打磨

**N4 构建缓存**
- 需求：服务级 `build.cache_dirs`（相对 workdir 的可再生依赖目录，如 `node_modules`），发布前从 `workspace/.cache/<svc>/` 还原、成功后回写；按锁文件哈希判定命中/失效；`build.cache_disable` 可关闭以复现干净构建。
- 现状依据：线上 5 个 jar 每次全量 Maven 打包、4 个静态前端每次全量 `npm ci`，典型构建 16~31 秒；单机 3.7G 内存下重构建并行受 `weight` 限制。
- 验收要点：缓存命中/未命中日志可辨；脏构建可通过关闭缓存复现；孤儿缓存目录纳入 cleanup 清理。
- 落地（0.3.4）：新增 `app/build_cache.py`（prepare/persist/prune + 锁哈希/slug/越界校验）；`runner._build` 执行命令前还原、成功后回写，失败/取消不回写；cleanup 阶段清理孤儿缓存目录；`service_store` 校验 `cache_dirs` 为字符串列表且不得越界、`cache_disable` 为布尔。Maven 本地仓库维持全局 `~/.m2` 共享，不纳入服务级缓存。12 条台账用例全部通过，全量 216 单测通过（1 skip）。
- 线上复核（0.3.4）：进程已加载新版本，12 条清单校验正常；4 个静态前端（liteerp-web、tcm-clinic-web、faq-console、reading-admin）已配置 `cache_dirs`（liteerp-web 为 `lite-erp-web/node_modules`，其余为 `node_modules`），5 个 Maven jar 与 3 个静态跳过条目不配缓存；`.cache` 目录在首次前端构建后生成，孤儿缓存由 cleanup 回收。

**N5 取消/回滚交互统一**
- 需求：原生 `confirm()` 替换为页面自定义二次确认弹窗，写明将覆盖当前版本/撤销的任务；危险操作红色口径与现有 `btn-danger` 一致。
- 落地（0.3.5）：`web/index.html` 新增通用 `#confirm-modal`；`web/app.js` 实现 Promise 化 `confirmDialog`（标题/正文/确认文案/危险口径），接入取消发布、版本回滚、删除服务三处；取消按钮、遮罩点击、Esc 均关闭且不发起原动作。后端接口零改动，复用既有 modal 与按钮样式。8 条台账用例全部通过，全量 221 单测通过（1 skip）。
- 线上复核（0.3.5）：进程已加载新版本，healthz 返回 version 0.3.5、引擎 idle；线上前端静态文件含 `#confirm-modal` 与 `confirmDialog`，原生 `confirm/window.confirm/alert` 调用为 0。取消发布、回滚两处弹窗在无运行中任务/历史版本时由通用弹窗机制复用，随线上实际发布与回滚操作一并观察。

**N6 UI 回归矩阵固化**
- 需求：把三内核 × 视口 × 关键场景固化为 `tests/ui_matrix.py`，纳入提交前自检；覆盖发布、日志筛选、回滚、移动端卡片/历史。

**N7 移动端弱网骨架屏**
- 需求：历史列表加载/加载更多时显示骨架占位；弱网与空态文案区分。

### P2 — 规模化后按需

- **N8 环境维度**：服务 `environment: production|staging|dev`，卡片/历史标签与过滤。
- **N9 编组顺序发布**：按 `group` 顺序入队依次发布，任一失败即停本组，已发布与未发布状态可见。
- **N10 定时发布**：服务级 cron，复用现有队列与并发槽位，冲突排队。
- **N11 服务粒度授权**：operator 可按服务授权发布/回滚，admin 管配置。
- **N12 耗时与产物趋势**：记录每次发布耗时、产物大小，前端近 30 次趋势线，不引入 Prometheus。

## 5. 线上核实结论（2026-12-27，线上环境实测）

- **R1 双远端配置（已核实，见 N0）**：代码机制可用；线上 12 条目中仅 2 条配镜像（xiushenji-server、xiushenji-h5）。GitHub 主源 4 条，其中 reading-platform / reading-admin / reading-app 无 `mirror_url`；reading-platform 近 60 条历史 4 次拉取因 GitHub 网络抖动失败、无回退。当前双仓直连与 Gitee 均可达（服务器经 mihomo 代理出网）。
- **R2 通知渠道（已核实）**：`server` 段未配置 `notify_channels`，飞书/钉钉/企微/微信机器人均未接入，与当前口径一致；代码侧多渠道路由与自检接口保留，待有真实群地址后再配。
- **R3 线上服务清单（已核实，见 3.2）**：12 个条目，5 jar + 7 静态；规划中的 faq 前端、tcm 前后端、读书网前后端已全部接入。本地 `services.local.yaml` 为开发态，不代表线上。
- **R4 docker（已核实）**：服务器 docker 不可用，生产未使用容器形态；docker 回滚置灰、镜像保留策略等相关问题本轮不列入需求。
- **补充观察**：faq-platform 配置展示端口 8082、健康检查走 8085（同进程双端口），不影响运行；历史有 1 次构建 `rc=1`，其后成功 10 次，视为偶发，不单列需求。平台当前 `max_parallel=3`，内存 68.1%、磁盘空闲 18.96G，探活 `db_ok: true`。

## 6. 明确不做（已决策边界，不再评估）

- 发布审批门、冻结窗口：operator 点发布即入队，出问题靠队列串行、健康检查自动回滚与重试兜底。
- PR 预览环境、多环境矩阵、多集群 K8s/Argo 同步。
- 通用 CI：测试矩阵、制品仓库、构建缓存服务化。
- Kafka/Redis 等外部队列；深色主题。
- 插件市场与一键服务模板。

## 7. 建议推进顺序

1. P0：N0 双远端镜像兜底（配置修复，已有失败实证）→ N1 健康总览 → N2 日志后端过滤 → N3 归档条目清理。
2. P1：N4 构建缓存 → N5 交互统一 → N6 矩阵固化 → N7 骨架屏。
3. P2 按服务数量与协作规模触发，不提前建设。
