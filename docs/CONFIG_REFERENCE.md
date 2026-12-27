# 配置与接口参考

deploy-hub 的完整配置项、自动发布（webhook）接入方式、发布队列行为与 HTTP API 一览。
README 只保留上手需要的部分，细节都在这里。

- 本地/服务器安装：见 [LINUX_DEPLOY.md](LINUX_DEPLOY.md)
- 界面与交互说明：见 [ui-review.md](ui-review.md)
- 返回值与真实配置示例以 `config/services.yaml` + `config/services.local.yaml`（gitignored）为准

---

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
| `build.cache_dirs` | 可选，相对 `build.workdir` 的可再生依赖目录列表（如 `["node_modules"]`）；构建前还原、成功后回写，按锁文件哈希判定命中/失效；空列表不启用缓存 |
| `build.cache_disable` | 可选布尔，默认 `false`；`true` 时跳过缓存还原与回写，用于复现干净构建 |
| `jar.runtime` | `systemd` / `nohup` / `none` |
| `jar.install_dir` | systemd 形态落包目录，平台只拷包并 `systemctl restart` |
| `jar.service_name` | systemd 单元名；环境变量与 JAVA_OPTS 由单元的 EnvironmentFile 管理 |
| `docker.up_command` | `docker compose -f ... up -d --build` |
| `docker.image_patterns` | 镜像轮转匹配前缀，如 `faq/server:*` |
| `static.source_dir` / `static.include` / `static.web_root` | 静态拷贝规则与目标目录；非归档 static 必须填 `web_root`，归档条目可留空 |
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
| `enabled` | `false` 临时停用（可恢复），前端与 API 拒绝触发发布/回滚/探测 |
| `archived` | `true` 归档退役，不再走平台部署、探测与异常计数；前端灰显并带「归档·不发布」徽章，可查版本/历史/配置；归档条目允许不填 `web_root` / `healthcheck` / `port`。与 `enabled` 任一为真即拦截发布与回滚 |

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

## API 一览

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/meta` | 版本、引擎状态、当前发布、正在运行列表 `running`、并发上限 `max_parallel`、队列长度、是否鉴权 `auth_enabled`、是否已开账号登录 `login_enabled`、当前身份、磁盘余量 `disk_free_gb`、平台自检提示 `warnings` |
| GET | `/api/me` | 当前身份：`name` / `role` / `source`（`token` 或 `session`）/ `must_change_password` / `auth_enabled` |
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
| GET | `/api/deploys/{id}/log?offset=N` | 日志纯文本；带 `offset`（已渲染行数）时只返增量。可选过滤参数：`q` 关键字（小写子串、忽略大小写）、`stage` 阶段标签（逗号分隔多值，行首 `[stage]` 命中任一）、`errors=1` 只留错误行、`tail=N` 过滤后只取最后 N 行；带任一过滤条件时忽略 `offset`。响应头 `X-Log-Total`（过滤前行数）/ `X-Log-Matched`（命中行数）/ `X-Log-Offset` / `X-Log-Truncated` |
| GET | `/api/deploys/{id}/stream?offset=N` | SSE：`line` / `commit` / `step` / `done` / `failed`。任务已结束时整段回放日志后收尾；`offset` 为前端已回填的行数，后端只补后面的行，避免界面出现重复日志。回放段支持与 `/log` 相同的 `q` / `stage` / `errors` / `tail` 过滤参数，增量事件流仍逐行透传 |
| GET | `/api/audit?limit=50&offset=0&actor=&action=` | 审计日志（仅 admin） |
| GET | `/api/notify` | 已配置的通知渠道（地址打码、是否加签）与默认策略 |
| POST | `/api/notify/test?only=feishu,wecom` | 通知自检：给每个渠道各发一条测试消息，返回逐条 `{type,url,ok,status,ms,detail}`（仅 admin） |
| POST | `/api/auth/login` | 账号密码登录，body `{username,password}` → `{token,expires_at,user}`；口令错 401、账号停用 403、连错过多 429 |
| POST | `/api/auth/logout` | 退出登录，删除当前会话 |
| POST | `/api/auth/password` | 改自己的口令，body `{old_password,new_password}`；成功后只保留当前会话 |
| GET | `/api/users` | 账号列表，不含口令哈希（仅 admin） |
| POST | `/api/users` | 新增账号，body `{username,password,role,display_name}` → 201；重名 409、口令不合规 400（仅 admin） |
| PATCH | `/api/users/{id}` | 改角色/启停/显示名/重置口令；不能动自己、不能停用或降级最后一个管理员（仅 admin） |
| DELETE | `/api/users/{id}` | 删除账号并清掉其会话（仅 admin） |

鉴权有两条通道，最终都是 `Authorization: Bearer <token>`：

- **账号密码**：`POST /api/auth/login` 换回会话令牌（默认 12 小时滑动续期，绝对上限 30 天），人在浏览器里用；前端存 `localStorage`（key `dh_token`）。
- **访问令牌**：`DEPLOY_HUB_TOKEN` 或 `server.users[].token`，脚本 / CI / 巡检用。

`GET /api/meta` 的 `login_enabled` 为 `true` 时，页面主入口是登录卡片，令牌框收起，只保留「改用访问令牌」入口；为 `false` 时行为与 0.3.x 一致。页面支持 `?token=<token>` 直达：前端读取后写入 `localStorage` 并从地址栏抹掉。接口返回 401 时，账号通道会亮出登录卡片，令牌通道会展开输入框。账号相关策略与初始化见 [账号登录与用户管理](LOGIN.md)。

## 账号相关环境变量

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `DEPLOY_HUB_ADMIN_USER` | `admin` | 首次初始化时建的管理员用户名 |
| `DEPLOY_HUB_ADMIN_PASSWORD` | 空 | 管理员初始口令；空则生成临时口令打到启动日志并置「必须改密」（仅在库中无账号时使用） |
| `DEPLOY_HUB_DEV_USERS` | 空 | `用户名:口令,用户名:口令`，一次建多个开发账户（`operator`），同样只在库中无账号时生效 |
| `DEPLOY_HUB_SESSION_HOURS` | `12` | 会话有效期小时数；持续使用会滑动续期，总时长不超过 30 天 |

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

## 健康检查与自保

`GET /healthz` 不需要令牌，给 systemd / 负载均衡 / 监控探活用：

```json
{"status":"ok","version":"0.3.6","uptime_sec":81234,"engine_status":"idle","running":0,
 "queue_len":0,"max_parallel":3,"disk_free_gb":12.4,"disk_level":"ok",
 "mem_used_mb":null,"mem_max_mb":null,"mem_percent":null,"db_ok":true,"db_error":""}
```

- `status` 为 `ok` / `degraded`（磁盘偏低但可发布）/ `blocked`（磁盘近满，拒绝新发布）；数据库 `SELECT 1` 失败时返回 **503**，`db_error` 带原因。
- 单实例锁：启动时在 `data_dir/.deploy-hub.lock` 写 pid，第二个实例直接启动失败并打印持有者 pid，避免两个进程抢同一个 SQLite 与发布目录；`kill -9` 留下的锁按 pid 存活情况自动接管。
- 磁盘保护：剩余低于 `disk_block_gb` 时手动发布与 webhook 都返回 507，日志写明剩余空间，顶栏同时显示黄/红横幅。
- 退出时给所有在跑的子进程发终止信号，不留孤儿 `mvn` / `npm`。
- 日志流：SSE 断线按 1/2/4/8/8 秒退避重连 5 次，重连带 `offset` 只补新行；仍失败降级为每 3 秒 `GET /log?offset=N` 补拉，面板顶部显示当前状态。
