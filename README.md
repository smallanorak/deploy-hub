# deploy-hub

> 当前版本 `0.1.0`（2026-12-18），变更记录见 [CHANGELOG.md](CHANGELOG.md)，许可为 [MIT](LICENSE)。

轻量级自托管发布平台：FastAPI 后端 + 无构建链原生单页前端。替代 Jenkins / Drone / ArgoCD 这类重型 CI，
面向「界面点一下 → git 拉代码 → 构建 → 部署 → 健康检查 → 轮转清理旧版本」的定制流水线。

不引入消息队列、不引入容器编排、不要求 Kubernetes；平台与目标服务同机执行，子进程串行跑流水线，
日志经 SSE 实时回显，发布记录落 SQLite。

## 特性

- **三种部署形态**：`jar`（systemd / nohup 裸跑）、`docker`（docker compose）、`static`（静态文件同步到 web_root）。
- **服务配置化**：git 地址/分支、构建命令、产物路径、部署形态、端口、保留份数、健康检查全部在 `config/services.yaml` 声明。
- **流水线 + 发布队列**：checkout → preflight → build → deploy → healthcheck →（rollback）→ cleanup，默认单任务串行执行；同一时间到达的多次发布先进队列（`server.queue_max`，默认 20），不再直接拒掉，前端能看到「排第几、前面还有几个」。同服务同分支同 commit 自动去重。配 `server.max_parallel` 后不同服务可并行，同一服务仍串行。
- **自动发布（webhook）**：按服务开启后，GitHub / Gitee / GitLab / 通用 webhook 推到指定分支即自动入队。各家用各自的签名头（GitHub `X-Hub-Signature-256` HMAC、Gitee/GitLab 明文 token），支持分支 glob 过滤、`watch_paths`、`allow_ips`、事件类型与删除分支过滤；同一 commit 已发布过直接回 `duplicate`，不重复构建。
- **发布前预检**：构建之前先查目标目录是否可写、systemd 单元是否存在、磁盘余量是否够新包的三倍，权限/路径问题 1 秒内暴露，不用等构建完才失败。
- **原子落包**：jar 先写同目录临时文件再 `os.replace`，不会出现「写了 20MB 的半包」；属主异常时给出可直接执行的 `chown` 提示。
- **失败自动回滚 + 手动回滚**：健康检查不通过时用上一版 `app.jar.bak.*` 还原并重启，回滚结果单独记一条 `rollback` 步骤；也可以从「版本」列表把任一历史成功版本再发一遍——回滚模式跳过 checkout/build，直接把产物还原并重启，当前版本先另存为 `*.pre-rollback.*`。
- **服务面板先说清"线上是什么"**：每张卡片显示线上当前版本（最近一次成功发布，回滚会标出来）、最近一次发布的结果与相对时间，以及本次耗时和该服务近 5 次成功发布中位数的对比（明显偏慢标红），不用点进「版本」再猜。
- **打开就知道该不该发**：顶部概览条四个数字——服务数 / 有更新的服务数 / 24h 失败数 / 队列与并发额度，点数字直接筛到对应范围。每张卡片标题右侧标出与远端的关系：`落后 N 个提交`（可点，直接带出变更预览的发布弹窗）/ `有新提交`（浅克隆算不出条数时）/ `远端不可读` / `已最新` / `上次失败` / `发布中`。卡片底部还有最近 10 次结果的小方块，悬停看时间、耗时与 commit。
- **发布前先说清发什么**：点「发布」后弹窗会算一次变更——「2 个提交 · 改 3 个文件 (+40/-8)」，展开是每条提交的 hash / 标题 / 作者 / 日期；与上次发布同一提交时直接提示「不会带进新代码」。取不到（没配 git、首次发布、浅克隆缺上一版）就说明原因，不挡发布。同一块里还列出改了哪些文件（`新增 / 修改 / 删除 / 改名` 彩色 chip + 完整路径，超过 20 个只列前 20）、健康检查地址与期望码、以及该服务近 5 次成功发布的参考耗时，等的时候心里有数。
- **历史行内就能处理**：历史表按天分组（今天 / 昨天 / MM-DD，组头带当天条数与失败数），失败行右侧直接给「重试」（同服务同分支同提交再排一次队）和「复制」（复制错误摘要）；详情抽屉右上还有「复制日志尾部」，一次复制最后 100 行贴到群里或 Issue。
- **批量发布**：operator 勾选卡片左上角复选框，底部浮出「已选 N 个 · 清空 · 逐个发布」，按名单依次入队，单个失败不影响其它服务，结束后汇总提示；只读账号不显示复选框。
- **队列可见可撤**：顶栏「排队 N」点开是队列明细——第几位、哪个服务、哪个分支、谁触发的、已经等了多少秒；operator 可以直接撤销排队中的任务，正在跑的仍在实时面板里取消。
- **实时日志**：SSE 逐行回显；历史任务先回放全量日志再收尾。日志按阶段分隔着色，`[error]`/`[stderr]` 单独标色，详情抽屉看历史日志与实时面板同一套着色。日志读取只取尾部（最后 5000 行 / 2MB），几十 MB 的 Maven 日志不会把进程内存打满。实时面板支持关键字筛选（命中高亮）和「只看错误」开关，几千行里找一处异常不用肉眼扫。
- **命令面板（Ctrl/⌘+K）**：搜服务直接跳转卡片或打开发布弹窗，也能执行「刷新」「只看有更新」「打开指标」「打开历史」「打开审计」，↑↓ 选择、Enter 执行、Esc 关闭；手机上同样可用。
- **近 7 天指标**：概览条多一个「7 日成功率」，点开是按服务统计的发布次数、失败数、成功率、P50 / P95 耗时（`GET /api/metrics?days=7`），只看已结束的任务；成功率低于 90% 标红，排障时先看这里再翻历史。
- **发布记录**：SQLite 存发布主表 + 步骤表，日志全文写 `data/logs/<id>.log`；历史列表按 20 条分页，「加载更多」增量拉取（`limit` + `offset`），支持按服务、状态、commit/操作人关键字筛选，另有「仅看失败」与「今天 / 近 7 天」快捷筛选（后端 `since`/`until` 闭区间，可与其它条件叠加）。历史行可 Tab 聚焦、回车进详情，Esc 关闭并把焦点归还。
- **重启自愈**：进程被 kill / 重启时，库里残留的 `running`、`queued` 记录会在下次启动时统一标成失败（错误信息写明「服务重启导致任务中断」），界面不会永远挂着一个点不动的「进行中」。
- **命令超时**：每条命令有硬超时（`build.timeout_sec`，默认 1800 秒），超时杀掉整棵进程树并让任务失败，卡死的编译不会永久占住唯一的 worker；git 操作另有 600 秒上限。
- **服务多了能找**：服务列表顶部可按服务名 / 分组 / 描述过滤（支持 Esc 清空），右侧显示「命中 / 总数」；配置里写了 `group` 就按分组加小标题，没写保持原来的平铺，不引入空标题。
- **前端设计令牌**：颜色、字号、间距、圆角、状态色统一收在 `web/style.css` 的 `:root`，状态色全部满足 WCAG AA 4.5:1，详见 `docs/ui-refine-plan.md`；≤640px 时历史表自动变成「一行一张卡」，手机上不用横向拖表格。
- **移动端可用**：同一套 H5 覆盖 Chromium / Firefox / WebKit 三内核与 280~1920px 视口；≤640px 顶栏只留品牌、引擎状态和 ☰，审计 / 通知自检 / 身份 / 令牌收进菜单，避免挤成三行；320px 起历史筛选工具栏自动换行不溢出，iOS 加到主屏带主题色与标题（`theme-color`、`apple-mobile-web-app-*`），微信内置浏览器与安卓 WebView 均已实测发布、回滚主路径；断网时提示「连不上 deploy-hub」而不是英文 `Failed to fetch`。
- **版本轮转**：jar/static 按目录保留最近 N 份；`install_dir` 里的 `app.jar.bak.*` 与回滚快照 `app.jar.pre-rollback.*` 按 `keep_count` 轮转；静态目录的 `*.legacy-*`、`*.pre-rollback-*`、`*.new-*` 同样按 `keep_count` 清理；docker 镜像按标签保留最近 N 个；发布日志按天数清理（默认 14 天，至少留 50 份）。
- **多通知渠道**：`server.notify_channels` 可配多条（飞书 / 钉钉 / 企微 / Slack / 通用 JSON），逐条独立发送，单条失败不影响其它渠道、更不影响发布；支持飞书、钉钉的加签校验。旧的 `notify_webhook` 仍可用，等价于一条通用渠道。配完可用顶栏「通知自检」一键验证：逐渠道显示送达与否、HTTP 状态、耗时和失败原因（飞书/钉钉的 `code` 报错也能识别，不只是看 HTTP 200）。
- **身份与审计**：`server.users` 配置 `viewer` / `operator` / `admin` 三档令牌；viewer 只读，operator 可发布、取消、回滚，admin 还能改服务配置、重载配置、删服务；不配 users 时退回「单 token = admin」。发布、取消、回滚、配置变更、webhook 收发全部写 `audit_log`（含操作人与来源 IP），保留 90 天且至少 2000 条。同一来源 IP 5 分钟内连续 30 次令牌错误会被锁 5 分钟（HTTP 429），挡掉令牌爆破和审计表灌水。
- **可选 Bearer 令牌**：设置 `DEPLOY_HUB_TOKEN` 或 `server.users` 后，API 与页面请求需带 `Authorization: Bearer <token>`；`DEPLOY_HUB_TOKEN` 始终视为 admin，避免 users 配坏后彻底进不去。
- **远程执行预留**：`app/executor.py` 定义了 `Executor` 抽象，本机 `LocalExecutor` 已实现，`RemoteSshExecutor` 占位待扩展，本期不启用。

## 目录结构

```
deploy-hub/
├── app/
│   ├── main.py        # FastAPI 路由、SSE、静态首页
│   ├── settings.py    # .env + services.yaml + services.local.yaml 深合并
│   ├── db.py          # SQLite：deploys / deploy_steps / audit_log，日志写文件
│   ├── events.py      # 按 deploy_id 内存广播
│   ├── executor.py    # Executor ABC + LocalExecutor（SSH 预留）
│   ├── auth.py        # 多用户令牌、角色判定、来源 IP
│   ├── webhook.py     # webhook 签名校验、事件解析、分支/路径过滤
│   ├── runner.py      # 队列 + 调度（可按服务并发）、流水线编排、回滚模式、取消
│   ├── deployers.py   # jar / docker / static 部署 + 预检 + 健康检查 + 回滚
│   ├── notify.py      # 多渠道路由通知（飞书/钉钉/企微/Slack/generic）
│   └── cleanup.py     # 目录/备份/日志/legacy 轮转、docker 镜像轮转
├── web/               # 原生 HTML/CSS/JS 单页，无框架无构建
├── config/
│   ├── services.yaml        # 可入库的服务模板（禁止写密钥）
│   └── services.local.yaml  # gitignored，本机/服务器覆盖与密钥
├── deploy/            # systemd / nginx 样例
├── scripts/           # 双仓推送脚本
├── docs/LINUX_DEPLOY.md  # 云服务器部署手册
├── docs/ui-review.md     # 使用体验评估与改进清单（含打分、对标、优先级）
├── tests/               # smoke_test.py 全链路冒烟；test_deploy_ops.py 轮转/原子替换单测
├── requirements.txt
└── .env.example
```

## 快速开始（本地）

```powershell
# 1. 安装依赖
pip install -r requirements.txt

# 2. 复制环境变量（密钥只放这里，不入库）
copy .env.example .env

# 3. 启动（默认 127.0.0.1:9900）
python -m uvicorn app.main:app --host 127.0.0.1 --port 9900
```

浏览器打开 `http://127.0.0.1:9900/`。改 `config/services.yaml` 或 `services.local.yaml` 后需重启进程生效。

本地冒烟测试（需先起 uvicorn）：

```powershell
python tests/smoke_test.py          # 全链路：触发、排队、日志回放
python -m unittest tests.test_deploy_ops -v      # 备份轮转、原子替换、日志清理
python -m unittest tests.test_webhook -v         # 签名、事件解析、分支/路径过滤
python -m unittest tests.test_queue_rollback -v  # 队列去重/上限/取消、三种形态回滚
python -m unittest tests.test_history -v         # 历史筛选：状态/关键字/时间范围与时区边界
python -m unittest tests.test_stream_offset -v   # SSE 回放按 offset 切片，避免日志重复
python -m unittest tests.test_preview tests.test_parallel tests.test_parallel_dispatch -v  # 变更预览、并发调度
```

## 服务配置

`config/services.yaml` 是可入库模板；真实环境用 `config/services.local.yaml`（已 gitignore）深合并覆盖，
数据库密码、JWT 密钥、访问令牌一律不写进 `services.yaml`。

字段速查：

| 字段 | 说明 |
|---|---|
| `name` | 服务唯一标识，API 与目录都用它 |
| `deploy_type` | `jar` / `docker` / `static` |
| `git.url` / `git.branch` | clone/fetch 目标；无 git 可留空走本地目录 |
| `build.command` | 构建命令（cwd = `build.workdir`）；`build.skip: true` 跳过 |
| `build.artifact` | jar 形态的产物相对路径（相对仓库根） |
| `build.timeout_sec` | 单条命令硬超时（秒），默认 1800；超时杀进程树并判失败 |
| `jar.runtime` | `systemd` / `nohup` / `none` |
| `jar.install_dir` | systemd 形态落包目录，平台只拷包并 `systemctl restart` |
| `jar.service_name` | systemd 单元名；环境变量与 JAVA_OPTS 由单元的 EnvironmentFile 管理 |
| `docker.up_command` | `docker compose -f ... up -d --build` |
| `docker.image_patterns` | 镜像轮转匹配前缀，如 `faq/server:*` |
| `static.source_dir` / `static.include` / `static.web_root` | 静态拷贝规则与目标目录 |
| `static.strategy` | `symlink`：版本目录 + 原子软链（推荐，回滚零拷贝）；`copy`：整棵目录原子切换——先复制到同级 `.new-<ts>`，再两次 rename，失败不会留空站，上一版另存 `.pre-rollback-<ts>` |
| `healthcheck.url` | 留空跳过；`expect_status` 可单值或列表 |
| `webhook.enabled` | `true` 才接收自动发布；默认关闭 |
| `webhook.provider` | `github` / `gitee` / `gitlab` / `generic`，决定用哪个签名头 |
| `webhook.secret` | 与代码平台里填的 Webhook 密钥一致；空则拒绝所有请求 |
| `webhook.branch_filter` | 触发分支，支持 glob（`main`、`release/*`），空则用 `git.branch` |
| `webhook.watch_paths` | 只有这些路径有改动才触发；`!` 前缀为排除；空=任意改动 |
| `webhook.allow_ips` | 只接受这些来源 IP，空=不限 |
| `keep_count` | 保留最近 N 份版本/镜像 |
| `group` | 可选，卡片分组标题（如 `业务系统` / `基础设施`）；留空归到「未分组」，最长 40 字符 |
| `weight` | 可选，该服务占几个并发额度，默认 1；Maven/npm 这类重构建配 2，配合 `server.max_parallel` 控制「同一时间只跑一个重构建」 |
| `enabled` | `false` 时前端与 API 拒绝触发 |

> systemd 形态说明：平台负责「拷新 jar 到 install_dir/app.jar + 重启单元」，数据库连接串、密钥、
> JAVA_OPTS 由该服务自己的 systemd 单元 EnvironmentFile（如 `/etc/faq-platform/env`）提供，平台不代填。

服务端全局项（`server` 段，`services.local.yaml` 可覆盖）：

| 字段 | 默认 | 说明 |
|---|---|---|
| `data_dir` / `workspace_dir` / `releases_dir` | `./data` 等 | 记录库、git 工作区、版本归档目录 |
| `queue_max` | `20` | 等待队列上限，超过返回 429 |
| `max_parallel` | `1` | 并发**额度**：默认 1 = 一次只跑一个；调到 2+ 后不同服务可并行、同一服务仍串行。每个服务占 `weight` 格（默认 1），所以「额度 3 + 重构建 weight 2」= 一个重构建 + 一个轻任务并行、两个重构建不并行。也可用环境变量 `DEPLOY_HUB_MAX_PARALLEL` 覆盖 |
| `public_base_url` | 空 | 通知消息里的详情链接前缀 |
| `log_keep_days` | `14` | 发布日志保留天数 |
| `log_keep_min` | `50` | 无论多旧，至少保留最近这么多份日志 |
| `audit_keep_days` / `audit_keep_min` | `90` / `2000` | 审计日志保留天数与下限条数 |
| `users` | 空 | `[{name,token,role}]`，role 为 `viewer`/`operator`/`admin`；空则单 token 模式 |
| `notify_webhook` | 空 | 旧的单地址通知，等价于一条通用渠道 |
| `notify_channels` | 空 | 多渠道路由，见下 |
| `notify_on` | `failure` | 默认策略：`failure`=只推失败/取消；`all`=全部；`off`=关闭 |
| `disk_warn_gb` | `2` | 数据盘剩余低于该值：顶栏告警 + `/healthz` 标 `degraded`，仍允许发布。环境变量 `DEPLOY_HUB_DISK_WARN_GB` |
| `disk_block_gb` | `0.5` | 剩余低于该值：拒绝新发布（HTTP 507），避免构建到一半写满盘。环境变量 `DEPLOY_HUB_DISK_BLOCK_GB` |
| `memory_warn_pct` | `80` | cgroup/系统内存占用超过该百分比时顶栏提示「并行构建可能被杀」 |

多通知渠道示例（`when` 就是该渠道自己的策略；写 `on` 也能用，但 YAML 会把裸 `on` 解析成布尔）：

```yaml
server:
  notify_channels:
    - type: feishu          # feishu | dingtalk | wecom | slack | generic
      url: https://open.feishu.cn/open-apis/bot/v2/hook/xxxx
      secret: ""            # 群机器人开了「签名校验」才填
      when: failure
    - type: wecom
      url: https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=xxxx
      when: all
```

`generic` 渠道收到的报文：

```json
{"source":"deploy-hub","event":"deployed","service":"faq-platform","deploy_id":"d6f48c03f43f",
 "status":"success","branch":"main","commit":"f053e427...","duration_ms":182340,
 "error":null,"actor":"cxb","mode":"deploy"}
```

## 自动发布（webhook）

1. 服务配置里打开 `webhook.enabled: true`，填 `provider` 与 `secret`，`/api/reload` 或重启生效。
2. 在代码平台把 webhook 指到 `https://<你的域名>/hub/api/hooks/<服务名>`，内容类型 `application/json`。
   - GitHub：Secret 填同一个值，会校验 `X-Hub-Signature-256`；
   - Gitee：WebHook 密码填同一个值，校验 `X-Gitee-Token`；
   - GitLab：Secret Token，校验 `X-Gitlab-Token`；
   - 通用：请求头 `X-Deploy-Token` 或 body 里带 `{"branch":"main","commit":"<sha>"}`。
3. 平台只处理 push 事件、非删除分支、命中 `branch_filter` 且命中 `watch_paths` 的推送；同一 commit 已经排过或发过会直接回 `duplicate`。
4. 返回码：`200` 已处理（含忽略/去重），`401` 签名不对，`404` 服务不存在或未开启自动发布，`413` 报文过大（>256KB），`503` 队列满。

## 发布流程与保护

每次发布按固定六段执行，任何一段失败都会立刻终止，后续阶段不再跑：

| 阶段 | 做什么 | 失败后果 |
|---|---|---|
| `checkout` | `ls-remote` 预读远端提交，fetch 后强制对齐；提交不一致直接中止 | 不会用旧代码发布 |
| `preflight` | 目标目录可写性、`app.jar` 属主、磁盘余量、systemd 单元存在性 | 1 秒内报出具体路径与修复命令 |
| `build` | 执行 `build.command`，产物必须存在 | 不触碰线上文件 |
| `deploy` | jar：备份旧包 → 原子替换 → `systemctl restart` | 旧包保留，可人工回退 |
| `healthcheck` | 按 `healthcheck.timeout_sec/interval_sec` 轮询 | 触发 `rollback` |
| `rollback` | 还原 `app.jar.bak.*` 并重启，再跑一次健康检查 | 步骤标红，日志里写明备份文件名 |
| `cleanup` | 版本目录、`install_dir` 备份（含回滚快照 `app.jar.pre-rollback.*`）、`*.legacy-*`/`*.pre-rollback-*` 静态目录、发布日志四处轮转 | 只影响磁盘占用 |

jar 形态写包时用的是「同目录临时文件 + `os.replace`」，所以即使目标文件属主是 root、平台以普通用户运行，
只要**目录**可写就能替换；目录也不可写时，预检阶段会直接给出：

```
发布前检查未通过：发布目录不可写：/opt/apps/faq（检查属主与权限）
```

需要人工修复时按提示执行 `sudo chown -R $(id -un):$(id -gn) /opt/apps/faq` 即可，不必每次都 chown 单个 jar。

## 健康检查与自保

`GET /healthz` 不需要令牌，给 systemd / 负载均衡 / 监控探活用：

```json
{"status":"ok","version":"0.3.0","uptime_sec":81234,"engine_status":"idle","running":0,
 "queue_len":0,"max_parallel":3,"disk_free_gb":12.4,"disk_level":"ok",
 "mem_used_mb":null,"mem_max_mb":null,"mem_percent":null,"db_ok":true,"db_error":""}
```

- `status` 为 `ok` / `degraded`（磁盘偏低但可发布）/ `blocked`（磁盘近满，拒绝新发布）；数据库 `SELECT 1` 失败时返回 **503**，`db_error` 带原因。
- 单实例锁：启动时在 `data_dir/.deploy-hub.lock` 写 pid，第二个实例会直接启动失败并打印持有者 pid，避免两个进程抢同一个 SQLite 和发布目录。进程被 `kill -9` 留下的锁会在下次启动时按 pid 存活情况自动接管。
- 磁盘保护：剩余低于 `disk_block_gb` 时手动发布与 webhook 都返回 507，日志写明剩余空间；顶栏同时显示黄/红横幅。
- 退出时给所有在跑的子进程发终止信号，不会留下孤儿 `mvn` / `npm`。
- 日志流：SSE 断线按 1/2/4/8/8 秒退避重连 5 次，重连时带 `offset` 只补新行；仍失败则降级为每 3 秒 `GET /log?offset=N` 补拉，日志面板顶部会显示当前状态。

## API 一览

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/meta` | 版本、引擎状态、当前发布、正在运行列表 `running`、并发上限 `max_parallel`、队列长度、是否鉴权、当前身份、磁盘余量 `disk_free_gb`、平台自检提示 `warnings` |
| GET | `/api/me` | 当前用户与角色 |
| GET | `/api/summary` | 一屏概览：每个服务与远端最新提交的关系（`current` / `behind` / `unknown` / `first` / `na`）、24h 失败数、队列与并发额度；远端按 3 并发查询且缓存 60 秒，读不到降级为 `unknown` 不报错 |
| GET | `/api/metrics?days=7` | 近 N 天（1~90）已结束发布的成绩：整体与按服务的 `total` / `success` / `failed` / `success_rate` / `p50_ms` / `p95_ms`；只算 `success` 与 `failed`，排队中与运行中没有耗时 |
| GET | `/api/services` | 服务列表（含最近一次发布、线上当前版本 `current`、耗时中位数 `typical_ms`、最近 10 次结果 `recent`、排队/进行中、webhook 是否开启、健康检查摘要 `healthcheck`） |
| GET | `/api/services/{name}` | 单个服务完整配置（剔除 env，webhook.secret 打码） |
| GET | `/api/services/{name}/yaml` | 编辑弹窗用 YAML 文本（env 不回显；含 webhook.secret，故限 admin） |
| GET | `/api/services/{name}/branches?refresh=false` | 远端分支列表（60 秒缓存，失败回落到默认分支） |
| POST | `/api/services/{name}/deploy` | 触发发布并入队，body `{"reason":"手动触发","branch":"develop"}`；返回 `202 {deploy_id, queued, position, ahead}`，同提交重复返回 200 `{duplicate:true}`，队列满 429，禁用 409，分支非法 422 |
| GET | `/api/queue` | 队列快照：`queue_max` / `max_parallel` / `running` 正在跑的任务列表 / 等待项（含位置与已等待秒数） |
| POST | `/api/deploys/{id}/cancel` | 取消：排队项直接摘除，运行中置中断信号 |
| GET | `/api/services/{name}/releases` | 可回滚版本列表（成功且有产物），标出当前线上版本；docker 服务额外带 `available`，镜像已被轮转清理的版本标为不可回滚 |
| POST | `/api/services/{name}/rollback` | 回滚，body `{"target":"previous"}` 或某个 `deploy_id`；跳过构建直接还原产物并重启 |
| POST | `/api/hooks/{name}` | 自动发布入口（不带 Bearer，靠签名自证） |
| GET | `/api/deploys?limit=20&offset=0&service=&status=&q=&since=&until=` | 历史记录，按时间倒序分页；`limit` 上限 200；`status` 取 `queued/running/success/failed/cancelled`；`q` 匹配 commit/触发方式/操作人/服务名；`since`、`until` 为 ISO 时间闭区间 |
| GET | `/api/deploys/{id}` | 发布详情 + 步骤时间线 |
| GET | `/api/services/{name}/preview?branch=main` | 发布前变更预览：上次成功发布到远端最新提交的提交列表（最多 20 条）、改动文件数与增删行，另带 `files`（`[{status,path}]`，状态为 git 的 A/M/D/R/C/T，最多 20 条）与 `files_truncated`；取不到时返回 `available:false` + 中文 `reason`，不阻塞发布 |
| GET | `/api/deploys/{id}/log?offset=N` | 日志纯文本；带 `offset`（已渲染行数）时只返增量，响应头 `X-Log-Total` / `X-Log-Offset` / `X-Log-Truncated` 便于前端对齐 |
| GET | `/api/deploys/{id}/stream?offset=N` | SSE：`line` / `commit` / `step` / `done` / `failed`。任务已结束时整段回放日志后收尾；`offset` 为前端已回填的行数，后端只补后面的行，避免界面出现重复日志 |
| GET | `/api/audit?limit=50&offset=0&actor=&action=` | 审计日志（仅 admin） |
| GET | `/api/notify` | 已配置的通知渠道（地址打码、是否加签）与默认策略 |
| POST | `/api/notify/test?only=feishu,wecom` | 通知自检：给每个渠道各发一条测试消息，返回逐条 `{type,url,ok,status,ms,detail}`（仅 admin） |

设置令牌后，请求带 `Authorization: Bearer <token>`；前端令牌存 `localStorage`（key `dh_token`）。
页面支持 `?token=<token>` 直达登录：前端读取后写入 `localStorage` 并从地址栏抹掉。已保存令牌时顶栏只显示「令牌」按钮，点开才出现输入框；接口返回 401 时输入框自动展开。
令牌对应 `server.users` 里的身份，顶栏显示「名字 · 角色」；退出登录清掉令牌即可。

## 发布队列

- 默认同一时刻只跑一个发布，其余进内存队列，按提交顺序执行；配了 `server.max_parallel`（默认 1）后可按不同服务并行，见下。
- 入队即落库（`status=queued`），前端卡片和顶栏都能看到排队数；取消排队项会把记录标成 `cancelled`。
- 去重：同服务 + 同分支 + 同 commit 只排一次；webhook 侧同 commit 已 `queued/running/success` 也直接返回已有记录。
- 上限 `server.queue_max`（默认 20），满了返回 429，避免一次推 100 个提交把机器压住。

### 并行发布（可选）

- `server.max_parallel`（或环境变量 `DEPLOY_HUB_MAX_PARALLEL`）是并发**额度**，默认 1 保持老行为；每个任务按服务配置的 `weight`（默认 1）占用额度，装不下就排队。
- 调度只按「服务」维度并发：**同一服务的两次发布永远串行**，因为两者共用 `workspace/<service>` 和 releases 目录，同时跑会互相覆盖。
- 按服务配置的典型用法（4C 机器）：`server.max_parallel: 3`，Maven 构建的 jar 服务 `weight: 2`，静态站不写（默认 1）。效果是「一个重构建 + 一个轻任务可以并行，两个重构建不会同时跑」，避免两个 Maven 抢内存。
- 队列为空时不会空转：没有可派发的任务就等任务结束信号再重新排，避免 100% 占 CPU。
- 顶栏在并发时显示「发布中 N 个」；`GET /api/meta` 与 `GET /api/queue` 都多了 `running`（正在跑的任务列表，含每个任务的 `weight`）与 `max_parallel` 字段，`current` 仍保留为第一个正在跑的任务，兼容旧前端。
- `weight` 会被夹在 `[1, max_parallel]` 之间：配得比额度还大也不会永远排不上，只是独占全部额度。
- 建议按机器给值：2C4G 用 2（重服务 weight 2，等于重服务之间串行）；4C 用 3 比较稳；构建重（Maven/npm）的服务一律 `weight: 2`。

### 分支选择

- `git.branch` 是服务的**默认分支**，不填按 `main` 处理。
- 发布弹窗里分支是文本输入框，默认填服务配置的分支，可改成 `develop`、`release/0.2.x` 等任意分支；选择的取值随发布记录落库，历史列表和详情里都能看到当次用的分支。
- 拉取前先用 `git ls-remote --heads` 预检：远端没有该分支就直接失败终止，不执行 clone/build，避免拿旧代码发出去。
- 分支名只允许 `字母/数字/._/-`，用于阻止把用户输入直接拼进 shell 命令。

## 通知渠道与自检

```yaml
server:
  public_base_url: https://example.com/hub
  notify_channels:
    - type: feishu          # feishu / dingtalk / wecom / slack / generic
      url: https://open.feishu.cn/open-apis/bot/v2/hook/xxx
      secret: xxx           # 飞书/钉钉开启加签时才要
      when: [fail]          # all / success / fail / rollback / off，也可写单个字符串
```

- 每个渠道独立发送，一条挂了不影响其余渠道，也不影响发布结果。
- 配完别等真实发布失败才发现地址写错：顶栏「通知自检」（admin 可见）会逐渠道发一条测试消息，列出送达状态、HTTP 码、耗时和失败原因；也可以直接 `POST /api/notify/test?only=feishu`。
- 飞书/钉钉的机器人在地址写错时 HTTP 仍返回 200，只有响应体里的 `code`/`errcode` 非 0，自检会把它标成失败并附上原始返回。
- 通知地址里的 hook token 在页面与接口回显时都是打码的，完整地址只在服务端配置里。

## 安全边界

- `.env`、`config/services.local.yaml`、`data/`、`releases/`、`workspace/`、`*.log` 均已 gitignore，禁止入库。
- 仓库内只允许出现占位符，真实密码、密钥、服务器地址一律走服务器侧未跟踪文件。
- 生产务必设置 `DEPLOY_HUB_TOKEN` 或 `server.users`，并由 nginx 提供 HTTPS。
- `server.users[].token`、`webhook.secret`、通知渠道的 `url`/`secret` 一律写在 `services.local.yaml` 或服务器侧未跟踪文件，不要进 `services.yaml`。
- webhook 入口不校验 Bearer，改用各家的签名头 + 可选 `allow_ips`；未配置 `secret` 时直接拒绝所有请求（不提供「裸奔」模式）。
- 角色最小化：给自动化/巡检发 `viewer` 令牌，给日常发布的人 `operator`，只有需要改配置的人才给 `admin`。

## 部署

见 [`docs/LINUX_DEPLOY.md`](docs/LINUX_DEPLOY.md)（Ubuntu：systemd 自托管 9900、nginx 反代域名、certbot HTTPS、多服务接入）。
