# deploy-hub 产品对标与优化方案

> 目标：把 deploy-hub 从"能用的自建发布脚本 + 界面"推到"一个人敢长期用的轻量发布平台"。
> 对标对象不是 Kubernetes 全家桶，而是 **Coolify / Vercel / Argo CD / GitLab CI** 这四类里各自最强的那一段能力。
> 本文只出方案，不含代码改动。

## 1. 结论摘要

现状是：**流水线本身很扎实（预检、原子落包、失败回滚、日志着色），但产品层缺三样东西**——自动触发、排队、可追溯的人。

| 判断 | 依据 |
|---|---|
| 流水线质量已经超过多数自建脚本 | 有 preflight、`os.replace` 原子落包、健康检查失败自动回滚、四处轮转清理，这些在 Coolify 之外的轻量方案里很少见 |
| 触发方式落后一个时代 | 主流产品都是 `git push` 即发布；deploy-hub 只有界面点和 API 调 |
| 并发模型是"拒绝"而不是"排队" | 第二个请求直接 409，人手一多就互相顶掉 |
| 谁发的发布说不清 | 单一 Bearer token，`trigger` 只是字符串"手动触发"，没有操作人 |
| 回滚能力只覆盖一半 | 只有 jar 形态、且只在健康检查失败时自动回滚到上一版；静态与 docker 无回滚，也不能手动指定版本 |
| 通知只有裸 webhook | 主流是飞书/钉钉/企微/Slack 直接可用，不需要用户自己写接收端 |

**建议本轮做 P0 五项**（webhook 自动发布、发布队列、手动回滚、通知渠道、操作人与审计），它们共同构成"敢交给别人用"的最小闭环；P1 是体验补强，P2 是规模化能力。

## 2. 现状盘点（代码事实）

| 能力 | 现状 | 位置 |
|---|---|---|
| 部署形态 | jar（systemd/nohup）、docker compose、static | `app/deployers.py` |
| 流水线 | checkout → preflight → build → deploy → healthcheck →(rollback)→ cleanup | `app/runner.py` |
| 并发 | 全局单锁，`Runner.trigger` 忙时抛 `BusyError` → HTTP 409 | `runner.py:49-56` |
| 触发 | 界面按钮 / `POST /api/services/{name}/deploy` | `main.py:185` |
| 鉴权 | 单 token，`Authorization: Bearer`，`_auth` 依赖 | `main.py:26-32` |
| 记录 | SQLite `deploys` + `deploy_steps`，日志落文件 | `app/db.py` |
| 通知 | 单一 `server.notify_webhook`，JSON 裸推 | `app/notify.py` |
| 前端 | 原生单页，设计令牌化，20 条分页 | `web/*` |
| 回滚 | 仅 jar，健康检查失败时还原 `app.jar.bak.*` | `deployers.py` |
| 配置 | yaml 深合并 + `/api/reload` 热重载服务清单 | `app/settings.py` |

## 3. 对标产品与选择理由

| 产品 | 取它哪一段 | 为什么值得学 |
|---|---|---|
| **Coolify** | push to deploy、watch paths、部署队列与"取消旧构建"、一键回滚、通知渠道、团队角色 | 同为自托管单机/多机方案，产品形态最接近，功能密度是标杆 |
| **Vercel** | Instant Rollback（不重建、域名直接指回旧版）、preview → production 的提升路径 | 回滚的产品交互做到极致：一个按钮，几秒生效 |
| **Argo CD** | 健康/漂移状态模型（Healthy / Progressing / Degraded / OutOfSync）、RBAC + 审计、Prometheus 指标 | 状态语义与可追溯性最成熟 |
| **GitLab CI** | 环境保护环境（protected environments）+ 部署审批、任务重试 | "生产发布要过人"的治理模型最完整 |

参考截图（均来自官方文档/首页）：

![Coolify 项目与环境列表](images/bench/coolify-projects.jpg)

![Vercel Instant Rollback 入口](images/bench/vercel-rollback.jpg)

![Vercel 提升预览到生产](images/bench/vercel-promote.jpg)

## 4. 能力对标矩阵

| 维度 | deploy-hub | Coolify | Vercel | Argo CD | GitLab CI |
|---|---|---|---|---|---|
| push 即发布 | ✗ | ✓（GitHub App / webhook） | ✓ | ✓（GitOps 轮询+webhook） | ✓ |
| 路径过滤（monorepo） | ✗ | ✓ Watch Paths | ✓ Ignored Build Step | – | ✓ rules:changes |
| 发布排队 | ✗（直接 409） | ✓ 队列 + 可取消旧队列 | ✓ | ✓ | ✓ |
| 手动回滚任意版本 | ✗（仅 jar 自动回上一版） | ✓ | ✓ Instant Rollback（不重建） | ✓ 回到任意 commit | ✓ Rollback environment |
| 预览/多环境 | ✗ | ✓ PR 预览 | ✓ 三档环境矩阵 | ✓ 多集群/多环境 | ✓ environments + tier |
| 发布审批 | ✗ | ✓ 团队权限 | ✓ Deployment Protection | ✓ 手动 Sync | ✓ Deployment approvals |
| 操作人身份 | ✗ | ✓ 团队成员 + 2FA | ✓ 账号 | ✓ SSO + RBAC | ✓ 角色 |
| 审计 | ✗ | ✓ | ✓ | ✓ 事件 + API 审计 | ✓ audit events |
| 通知渠道 | 裸 webhook | Discord/Telegram/Email | 邮件/Slack | 通知控制器 | 邮件/Slack/Webhook |
| 健康状态模型 | 单次健康检查 | 运行状态 + 监控 | Ready/Error | Healthy/Degraded/OutOfSync | 部署状态 |
| 指标 | ✗ | ✓ 服务器/磁盘监控 | ✓ Analytics | ✓ Prometheus | ✓ |
| 定时任务 | ✗ | ✓ Scheduled tasks | ✓ Cron Jobs | – | ✓ schedules |
| 构建缓存 | ✗（每次全量） | ✓（可 force 重建） | ✓ | – | ✓ cache |
| 部署形态 | jar / docker / static | 容器为主 | 前端/函数 | K8s | 任意 |
| 资源占用 | 极低（无容器、无 K8s） | 中（Docker） | 云服务 | 高（K8s） | 高 |

结论：**deploy-hub 的差异化在"零容器依赖 + 单机 + 三种形态通吃"**，不该去追 K8s 与多集群；该补的是主流产品的"操作层"能力——触发、排队、回滚、通知、身份。

## 5. 差距归因

1. **触发层**：只有拉式（人点），没有推式（代码推）。这是使用频次最高的入口，缺了它平台永远只是"应急工具"。
2. **并发层**：单锁 + 拒绝，把"排队"这件平台该做的事推给了人。
3. **恢复层**：回滚绑在健康检查失败上，且只覆盖 jar；出事时人想手动回一个已知好版本，没有入口。
4. **通知层**：把"发消息"这件通用的事留给用户自己实现，属于把复杂度外包。
5. **治理层**：没有"谁"的概念，审计、审批、角色都无从谈起。

## 6. P0 方案（建议本轮做完）

### P0-1 push 即发布：Git Webhook

**目标**：`git push` 到配置分支后自动触发发布，支持路径过滤与去重，默认关闭、逐服务开启。

**配置**（`services.yaml` 服务项下新增）：

```yaml
webhook:
  enabled: true                 # 默认 false，显式开启
  provider: github              # github | gitee | gitlab | generic
  secret: ""                    # 写 services.local.yaml；GitHub 用 HMAC，Gitee/GitLab 用明文 token
  branch_filter: ["main", "release/*"]
  watch_paths: ["apps/api/**", "!apps/api/**/*.md"]   # 空表示不限制
  allow_ips: []                 # 可选，为空不限制
```

**接口**：`POST /api/hooks/{service}`

- 校验顺序：服务存在 → `webhook.enabled` → IP 白名单 → 签名 → 事件类型 → 分支 → 路径 → 去重 → 入队。
- 签名：GitHub `X-Hub-Signature-256: sha256=<hmac>`（HMAC-SHA256，常量时间比较）；Gitee `X-Gitee-Token`；GitLab `X-Gitlab-Token`；`generic` 用 `X-Deploy-Token`。
- 事件：GitHub `push`；Gitee `Push Hook`；GitLab `object_kind=push`；其它一律 202 + `ignored`，不报错（避免 webhook 面板一片红）。
- 响应：`{"accepted": true, "deploy_id": "...", "queued": true, "commit": "abc1234"}`；重复 commit 返回 `{"accepted": false, "reason": "duplicate"}`。
- 请求体上限 256KB，超出 413。

**去重**：查 `deploys` 中同 service + 同 commit 的最近一条，状态为 `queued`/`running`/`success` 时直接返回 duplicate；失败记录允许重发。

**改动文件**：

| 文件 | 改动 |
|---|---|
| `app/webhook.py`（新增） | `verify(provider, headers, body, secret)`、`parse_push(provider, payload)` → `{branch, commit, changed_paths}`、`match_paths(patterns, paths)` |
| `app/main.py` | 新增 `POST /api/hooks/{name}` 路由（不挂 `_auth`，用签名自证）；`/api/services/{name}` 返回体剔除 `webhook.secret` |
| `app/settings.py` | 无需改结构（服务级字段直接透传）；新增 `public_base_url` 读取，供通知里拼详情链接 |
| `app/runner.py` | `trigger()` 增加 `via`、`commit` 参数，记录触发方式与预期 commit |
| `app/db.py` | `create_deploy` 增 `trigger_type`、`expected_commit` 字段 |
| `web/app.js` | 服务卡片显示"自动发布：开/关"小标记；配置抽屉里只读展示 hook 地址（可一键复制） |
| `docs/LINUX_DEPLOY.md` | 补 GitHub/Gitee/GitLab 三家的 webhook 配置步骤 |

**验收**：

1. GitHub 仓库推送一次空提交 → 30 秒内出现 `queued/running` 记录，`trigger=push`。
2. 改一个 `docs/*.md`（不在 watch_paths）→ 返回 `ignored`，不产生发布。
3. 伪造签名 → 401；不带签名 → 401。
4. 连点三次同一 commit → 只产生一条发布。

### P0-2 发布队列（替代 409）

**目标**：忙时入队而不是拒绝，队列可见、可取消、可去重。

**设计**：

- `Runner` 内部改为 `asyncio.Queue` + 单 worker 协程；`trigger()` 只入队并返回 `position`。
- 队列上限 `server.queue_max`（默认 20），满则 429。
- 去重键 `service_name + branch + commit`（commit 未知时用 `service + branch + reason`）。
- 取消：`queued` 状态直接从队列摘除并置 `cancelled`；`running` 走现有 cancel 事件。
- 队列快照 `GET /api/queue` → `[{deploy_id, service, branch, position, enqueued_at}]`；`/api/meta` 增加 `queue_len`。

**语义变化**：`POST /deploy` 忙时由 409 改为 202 + `{queued: true, position: 2}`；前端弹 toast"已排队，前面还有 2 个"。

**改动文件**：

| 文件 | 改动 |
|---|---|
| `app/runner.py` | 新增 `_queue: asyncio.Queue`、`_worker()` 常驻消费、`_queued: dict[str, dict]`；`trigger()` 改为入队；`cancel()` 支持摘队列；`snapshot()` 返回队列 |
| `app/db.py` | `status` 增加 `queued`；新增 `queued_at`、`queue_seq`；`list_deploys` 支持按状态过滤 |
| `app/main.py` | 新增 `GET /api/queue`；`/api/meta` 加 `queue_len`；`deploy` 返回 202 |
| `web/app.js` | 顶栏加排队胶囊（`N 个排队`）；历史表新增 `排队中` 状态徽章配色；触发后提示排队位次 |
| `web/style.css` | 新增 `.st-queued` 状态色（对比度 ≥4.5:1） |
| `tests/smoke_test.py` | 并发断言从"409"改为"202 + 排队位次 1、2" |

**验收**：连续触发三次，队列长度 3、依次执行；取消排队中的第二个，历史里显示"已取消"，第三个正常发布。

### P0-3 手动回滚到指定版本

**目标**：出事后一键回到任一保留中的历史版本，不重新构建。

**接口**：`POST /api/services/{name}/rollback`，body `{"target": "previous" | "<deploy_id>"}`。

**实现分形态**：

| 形态 | 回滚动作 | 依赖 |
|---|---|---|
| jar | 从 `releases/<service>/<version>/app.jar` 取目标版本 → 原子替换 `install_dir/app.jar` → `systemctl restart` → 健康检查 | 保留的 release 目录 |
| static | 用目标版本的构建产物目录覆盖 `web_root`（先备份当前为 `*.legacy-*`） | 同上 |
| docker | `docker tag <保留镜像> <当前 tag>` 后 `up -d` | `image_patterns` 保留的镜像 |

**约束**：

- 目标版本必须落在 `releases_dir/<service>/` 下，路径 join 后 `resolve()` 再校验前缀，防穿越。
- 超出 `keep_count` 已清理的版本，返回 409 并说明"该版本已被轮转清理，可回滚范围：最近 N 份"。
- 回滚本身记一条新发布：`trigger=回滚`，`parent_id` 指向目标，`status` 正常流转，前端历史里带"回滚"标签。
- 回滚不触发 `build` 阶段，阶段顺序变为 checkout(跳过) → preflight → deploy → healthcheck →(rollback)→ cleanup。

**改动文件**：

| 文件 | 改动 |
|---|---|
| `app/deployers.py` | 新增 `rollback_jar(svc, release_dir)`、`rollback_static(svc, release_dir)`、`rollback_docker(svc, image_tag)`；复用现有健康检查函数 |
| `app/runner.py` | `_run` 支持 `mode="rollback"`，跳过 build；新增 `trigger_rollback()` |
| `app/db.py` | 新增 `parent_id`、`mode` 字段；`releases` 列表查询（按服务列可用版本） |
| `app/main.py` | 新增 `POST /api/services/{name}/rollback`、`GET /api/services/{name}/releases` |
| `web/app.js` | 详情抽屉底部"回滚到此版本"按钮（二次确认，写明将覆盖当前版本）；服务卡片菜单加"回滚上一版" |
| `web/style.css` | 危险操作按钮 `.btn-danger`（浅色底、红字、hover 实心） |

**验收**：jar 服务发两版，回滚到上一版 → 健康检查通过、commit 显示目标版本、`parent_id` 正确；回滚到已被清理的版本 → 409 且提示可回滚范围。

### P0-4 通知渠道（飞书/钉钉/企微/Slack）

**目标**：配了地址就能收到人话，不用自己写接收端。

**配置**：

```yaml
server:
  notify_channels:
    - type: feishu
      url: "https://open.feishu.cn/open-apis/bot/v2/hook/xxx"
      secret: ""            # 机器人开启签名校验时填
      on: failure           # failure | all
    - type: wecom
      url: "..."
      on: all
```

保留 `notify_webhook`（`type: generic`），老配置继续生效。

**消息内容**（各渠道统一语义，格式按渠道适配）：

```
[deploy-hub] 发布失败 · faq-platform
分支 main · commit f053e42 · 耗时 24.3s
错误：健康检查超时（http://127.0.0.1:8085/drill）
详情：https://<public_base_url>/hub/#/deploy/<id>
```

- 飞书：`msg_type=interactive` 或 `text`；签名 = `base64(HMAC-SHA256(timestamp + "\n" + secret))`。
- 钉钉：`markdown` 类型，签名 `timestamp&sign`。
- 企微：`markdown`，无需签名。
- Slack：`blocks` 简化版。
- 统一：5s 超时、失败重试 1 次、逐渠道独立失败不影响其它渠道、全部吞异常。

**改动文件**：`app/notify.py` 重写为渠道分发器（`send_all(payload, log)`、`_feishu/_dingtalk/_wecom/_slack`）；`app/settings.py` 读 `notify_channels`；`app/runner.py` 结束处改调 `send_all`；`README.md` 补配置示例；`tests/recv_webhook.py` 保留作 generic 通道测试。

**验收**：配置一个飞书渠道 + `on: all`，成功与失败各发一次，消息里服务名/commit/耗时/链接齐全；填错 url 时日志只有一行 warn，发布状态不受影响。

### P0-5 操作人身份与审计

**目标**：谁发的、谁改的，能查。

**设计**：

- `server.users: [{name, token, role}]`（`role: admin | operator | viewer`，缺省 admin）。`_auth` 从 token 反查用户，写入 `request.state.user`。
- 未配置 `users` 时回退到单 `token`，用户名为 `admin`（向后兼容）。
- 审计表 `audit_log(id, at, actor, action, target, detail, ip)`，记录 `deploy.trigger`、`deploy.cancel`、`deploy.rollback`、`service.create/update/delete`、`config.reload`、`token.login_failed`。
- `GET /api/audit?limit=50&offset=0&actor=` 分页查询；前端"审计"抽屉。
- `deploys.trigger_actor` 落库，历史表"触发人"列展示。

**改动文件**：

| 文件 | 改动 |
|---|---|
| `app/auth.py`（新增） | `resolve_user(request)`、`require_role(*roles)` 依赖；常量时间比较 token |
| `app/db.py` | 新建 `audit_log` 表 + `add_audit()` / `list_audit()`；`deploys` 增 `trigger_actor` |
| `app/main.py` | `_auth` 改为通用依赖并注入用户；各写操作调用 `db.add_audit`；新增 `/api/audit`；`/api/meta` 返回 `user` |
| `app/runner.py` | `trigger()` 接收 `actor` 并落库 |
| `web/app.js` | 顶栏显示当前用户名 + 退出；历史表新增"触发人"列；新增审计抽屉 |
| `web/index.html` | 表格表头加一列；顶栏用户区 |
| `web/style.css` | `.actor`、`.audit-row` 样式 |
| `README.md` | 多用户配置示例与角色说明 |

**验收**：配置两个用户，A 触发发布、B 登录查看 → 历史显示 A；A 改服务配置后 `/api/audit` 有对应记录；viewer 调用 deploy 返回 403。

## 7. P1 方案（体验补强）

| 项 | 设计要点 | 主要改动 |
|---|---|---|
| **环境维度** | 服务增 `environment: production\|staging\|dev`；卡片与历史表显示环境标签；发布弹窗默认按环境过滤 | `app/settings.py` 校验值域、`web/app.js` 渲染、`web/style.css` 标签色 |
| **构建缓存** | 服务增 `build.cache_dirs: ["node_modules", ".m2"]`；发布前从 `workspace/.cache/<service>/` 还原、成功后打包回写；`build.cache_key` 支持按 lock 文件哈希失效 | `runner.py` 缓存还原/回写两步、`cleanup.py` 缓存轮转 |
| **变更预览** | checkout 后 `git log --oneline <last_success>..<new> --max-count=20`，写入 `deploys.change_summary`；详情抽屉展示"本次变更 N 个提交" | `runner.py`、`db.py`、`web/app.js` |
| **日志检索** | 前端按关键字/阶段过滤（纯前端，不请求后端）；`GET /log?download=1` 下载；`/log?tail=200` 只取尾部 | `main.py`、`web/app.js` |
| **服务健康总览** | `GET /api/services/health` 并发探测：端口 LISTEN、systemd active、磁盘余量；卡片右上角状态点（Healthy / Degraded / Unknown） | `app/health.py`（新增）、`main.py`、`web/app.js` |

## 8. P2 方案（规模化，按需）

| 项 | 说明 |
|---|---|
| 发布审批门 | `service.approval.required: true` + 审批人列表；`queued` 后进入 `pending_approval`，前端出现"批准/拒绝"；对齐 GitLab protected environments 的最小模型 |
| 角色细化 | viewer 只读、operator 可发布、admin 可改配置/回滚；按服务粒度授权 |
| 定时发布 | 服务级 cron（每日构建、夜间发布），复用队列，冲突时排队 |
| 服务编组 | `group: [faq-platform, faq-console]` 顺序发布，任一失败即停 |
| 指标趋势 | 记录每次发布的耗时/产物大小，前端画 30 次趋势线（不引入 Prometheus） |
| PR 预览环境 | 需要泛域名解析 + 端口分配，单机成本高，除非有真实需求否则不做 |

## 9. 界面与交互优化（与主流对照）

| 位置 | 现状 | 对标做法 | 建议 |
|---|---|---|---|
| 服务卡片 | 名称/形态/端口/分支/保留/最近发布 | Coolify 卡片带状态点 + 域名 + 服务器 | 右上角加健康状态点；底部加"自动发布"标记 |
| 历史表 | 时间/服务/分支/触发人/状态/commit/耗时/错误 | GitLab 流水线表有阶段可视化 | 状态列前加阶段进度点（复用详情步骤数据）；"回滚"记录加标签 |
| 详情抽屉 | 步骤 + 日志 | Vercel 部署页有"Promote/Rollback"主操作 | 顶部右侧加主操作按钮组（回滚/重发） |
| 顶栏 | 引擎状态 + 令牌 | Vercel 顶栏有团队/项目切换 | 加当前用户 + 队列胶囊 |
| 空态 | 有 | – | 补"第一次发布"引导（复制 webhook 地址、触发示例） |

视觉上不再大改：上一轮已完成令牌化与对比度校准，本轮只新增状态色与标签组件，沿用现有 `:root` 变量。

## 10. 逐文件改动汇总

| 文件 | P0 | P1 | P2 |
|---|---|---|---|
| `app/webhook.py` | 新增：签名校验、事件解析、路径匹配 | – | – |
| `app/auth.py` | 新增：用户解析与角色依赖 | 角色细化 | 服务级授权 |
| `app/health.py` | – | 新增：端口/单元/磁盘探测 | – |
| `app/runner.py` | 队列、触发来源、回滚模式 | 缓存还原、变更摘要 | 编组、定时 |
| `app/deployers.py` | 三形态回滚 | 缓存回写钩子 | – |
| `app/db.py` | 新字段 + `audit_log` 表 | `change_summary` | 指标表 |
| `app/main.py` | hooks、queue、rollback、audit 路由 | health、log 下载 | 审批路由 |
| `app/notify.py` | 渠道分发器重写 | – | – |
| `app/settings.py` | `public_base_url`、`queue_max`、`users`、`notify_channels` | `environment`、`cache_dirs` | `approval`、`cron`、`group` |
| `web/app.js` | 排队/触发人/回滚/审计/自动发布标记 | 环境标签、日志过滤、健康点 | 审批、编组 |
| `web/index.html` | 表格加列、抽屉操作区、审计抽屉 | 过滤条 | 审批弹窗 |
| `web/style.css` | `.st-queued`、`.btn-danger`、`.queue-pill` | `.tag-env`、`.health-dot` | – |
| `tests/` | webhook 单测、队列冒烟、回滚单测 | 缓存单测 | – |
| `docs/` | webhook 配置手册、多用户手册 | – | 运维手册 |

## 11. 工作量与排期

| 批次 | 内容 | 估时 |
|---|---|---|
| P0-1 | webhook 自动发布（含三家 provider） | 1.5 人日 |
| P0-2 | 发布队列 | 1.5 人日 |
| P0-3 | 三形态手动回滚 | 2 人日 |
| P0-4 | 通知渠道 | 1 人日 |
| P0-5 | 用户与审计 | 1.5 人日 |
| **P0 合计** | | **约 7.5 人日** |
| P1 合计 | 环境/缓存/变更预览/日志检索/健康总览 | 约 4 人日 |
| P2 合计 | 审批/角色/定时/编组/指标 | 约 6 人日 |

建议按 P0-2 → P0-1 → P0-5 → P0-3 → P0-4 的顺序做：队列是其它功能的地基（webhook 也要入队），身份是回滚与审计的前置。

## 12. 风险与回退

| 风险 | 影响 | 对策 |
|---|---|---|
| webhook 暴露公网被扫 | 被刷发布 | 默认关闭 + 强制签名 + 可选 IP 白名单 + 去重 |
| 队列让"连点"变成多次发布 | 重复占资源 | service+branch+commit 去重；`queue_max` 上限 |
| 回滚覆盖当前版本后无法再回 | 双向不可逆 | 回滚前把当前版本另存为 `<version>.pre-rollback`，`keep_count` 内可见 |
| 审计表无限增长 | 磁盘 | 与日志同策略：保留 90 天且至少 2000 条 |
| 多用户配置写错导致锁死 | 无法登录 | 未配置 `users` 时回退单 token；`DEPLOY_HUB_TOKEN` 始终有效 |
| 缓存还原带来脏构建 | 构建结果不可信 | 缓存按 lock 文件哈希失效；`build.cache_disable: true` 可关闭 |

## 13. 验收清单

- [ ] push 到 `main` 自动发布；改文档不触发；伪造签名 401；同 commit 去重
- [ ] 连点三次进队列，位次正确，可取消排队项
- [ ] jar / static / docker 三种形态各回滚一次成功，`parent_id` 与耗时正确
- [ ] 飞书、钉钉、企微至少各发一条成功消息，链接可点开详情
- [ ] 两个用户分别触发，历史"触发人"正确；viewer 不能发布
- [ ] `/api/audit` 能查到触发、回滚、改配置、登录失败
- [ ] 老配置（单 token + `notify_webhook`）不改一行仍能跑
- [ ] 单测与冒烟全绿，线上服务 `systemctl is-active` 为 active

## 14. 明确不做

- 不引入容器编排、多集群、Kubernetes 同步（与 Argo CD 正面竞争没有意义）。
- 不做通用 CI（不跑测试矩阵、不做 artifact 仓库）——deploy-hub 只负责"代码 → 运行"这一段。
- 不做 PR 预览环境直到有真实需求（需要泛域名与端口池，成本远超收益）。
- 不做插件市场与 360+ 一键服务（Coolify 的护城河，不是我们的战场）。
## 15. 落地记录（2026-12-13）

P0 五项已按第 6 节实施并在本地全链路验证（见 	ests/test_webhook.py、	ests/test_queue_rollback.py、	ests/smoke_test.py）：

| 项 | 落地位置 | 验证方式 |
|---|---|---|
| P0-2 发布队列 | 
unner.py 单 worker + 内存队列；POST /deploy 返 202；GET /api/queue | 冒烟里连续两次发布，第二次 position 正确 |
| P0-1 webhook | webhook.py + POST /api/hooks/{name} | 21 条单测；本地 generic 通道真实入队、同 commit 回 duplicate、错 token 401 |
| P0-5 身份与审计 | auth.py + audit_log + GET /api/audit | 三档令牌实测：viewer 发布 403、operator 改配置 403、无令牌 401 |
| P0-3 手动回滚 | POST /api/services/{name}/rollback + deployers.rollback_to_release | static 真实回滚成功（mode=rollback、parent_id 指向目标）；jar/static/docker 三形态单测 |
| P0-4 通知渠道 | notify.py 多渠道路由 | 本地 generic 接收端收到报文，含详情链接 |

实施中修掉的两个坑：

1. commit 原本只在发布结束才落库，导致 webhook 去重查不到排队/进行中的记录——改为入队即写 commit。
2. YAML 1.1 会把 on: 解析成布尔键 True，通知渠道的 on 策略读不到——notify.py 同时认 on/True/when，文档统一写 when。

尚未落地（P1/P2）：飞书/钉钉/企微真实群机器人未接（无地址），docker 回滚只能 retag 现有镜像（镜像被清理时会明确报错）。

## 16. 收尾补齐（2026-12-13，第二轮）

P0 上线后暴露的三个尾巴，逐个处理：

| 事项 | 方案 | 结果 |
|---|---|---|
| 线上仍是单令牌等于 admin | 生成三个随机令牌写进 `services.local.yaml` 的 `server.users`：`ops`（operator）、`guest`（viewer），`DEPLOY_HUB_TOKEN` 继续兜底 admin | 三档权限线上实测：viewer 发布 403、operator 改配置 403、admin 正常；页面顶栏显示「名字 · 角色」 |
| 通知渠道没有真实地址可验 | 新增 `GET /api/notify`（渠道清单，地址打码）与 `POST /api/notify/test`（逐渠道发测试消息），前端顶栏加「通知自检」 | 飞书/钉钉地址写错时 HTTP 仍 200、只有响应体 `code` 非 0，自检按 `code` 判失败并回显原文；网络异常/5xx/超时同样逐条标注 |
| GitHub 推送长期不通 | 本机直连与 7890 代理均失败，服务器侧也超时；Gitee 始终可用 | 结论：网络问题不是代码问题，本地累积提交由 Gitee 承载；需要一次能访问 GitHub 的网络环境手动 push |

自检接口返回结构：

```json
{"results":[{"type":"feishu","url":"https://open.feishu.cn/open-apis…f3a9c1",
  "ok":false,"status":200,"ms":318,"detail":"{'code': 19021, 'msg': 'sign match fail'}"}],
 "ok":0,"total":1}
```

新增测试 `tests/test_notify.py`（16 条）：渠道合并（新旧字段、单条 dict、缺 url 跳过、未知类型回落 generic）、飞书/钉钉签名拼装、`when` 策略、地址打码、自检的 200-但-code-非0、5xx、网络异常、按类型过滤。

判读：通知自检是「配完立刻能验证」的关键一环，否则通知渠道只有在真发布失败时才暴露问题，等于没有。

## 17. 代码审查与加固（2026-12-13，第三轮）

停了推送，先做一轮本地审查。下面是审出来的问题与处理口径。

### 17.1 已修

| 问题 | 风险 | 处理 |
|---|---|---|
| `/api/services/{name}/yaml` 只要 viewer | 导出的 YAML 带 `webhook.secret`，只读账号等于拿到仓库侧密钥 | 接口提权到 admin；页面「编辑」本来就只对 admin 显示 |
| webhook 先 `await body()` 再判 256KB | 大包请求整个读进内存 | 先看 `Content-Length`，超限直接 413 |
| 回滚快照不参与轮转 | `app.jar.pre-rollback.*`、`<web_root>.pre-rollback-*` 只增不减 | 并入 `keep_count` 轮转，新增 `.new-*` 清理 |
| 通知在 worker 收尾里串行发 | 三个渠道都超时会把队列堵十几秒 | 先推终止事件、释放 worker，再在线程池发；结果只追加到日志 |
| `_execute` 前半段抛错不复位 `_current_id` | 引擎永久"忙"，后续任务全堵 | `_loop` 兜底复位 |
| `events.publish` 阻塞写队列 | 慢订阅者（队列满 1000）反向卡住发布 | `put_nowait` + `QueueFull` 丢弃；退订清空 key |
| `meta.auth_enabled` 只看环境变量 token | 只配 `users` 时前端不显示令牌框 | 改用 `auth.auth_required()` |
| SQLite 默认无 WAL | 并发轮询偶发 `database is locked` | `journal_mode=WAL` + `busy_timeout=5000` |
| `reload()` 只换配置不刷新运行期字段 | 改了 `queue_max` 要重启才生效 | `_refresh_runtime()` 热更新队列上限、日志/审计保留、`public_base_url` |
| 前端每 5 秒轮询失败都弹 toast | 断网时一直弹 | 加 `metaError`，只弹一次；实测 16 秒内 1 次（改前 3 次） |

### 17.2 本轮新增加固

**静态 copy 模式改为原子切换。** 原实现直接往 `web_root` 里覆盖、先删后铺，中途失败会留半个站点甚至空站。现在统一走 `_swap_static_tree()`：整棵复制到同级 `.new-<ts>` → 原目录 rename 成 `.pre-rollback-<ts>` → 新目录 rename 成 `web_root`。两次 rename 都是同盘操作，最坏情况只多一个临时目录，线上仍是旧内容；顺带能带走上一版残留的旧文件（原实现只覆盖同名文件）。回滚走的也是同一个函数。

切换目录名精确到秒，同一秒内连发两次会撞名——Windows 上往已存在目录 rename 直接报"拒绝访问"，已加 `_unique_sibling()` 补 `-1/-2` 后缀。这个坑是本地冒烟连发两次时踩出来的，不是推演。

**docker 回滚目标可用性。** `keep_count` 会把旧镜像 prune 掉，但版本列表照样列出来，点回滚才报 `docker tag 失败`。`/api/services/{name}/releases` 现在对 docker 服务额外跑一次 `docker images --no-trunc`（按 ID 前缀比对，一次调用查完全部版本），给每条记录补 `available`；前端把不可用的标「镜像已清理」并置灰按钮，hover 提示重新发布。docker 不可用或超时返回空字典，按可用处理，不会误报。

### 17.3 审查结论：不改

- **SSE 令牌不进 URL**：前端用的是 `fetch` + `Authorization` 头（`streamDeploy`），不是 `EventSource`，所以后端不需要发短期 ticket。唯一会进 nginx access log 的是「`?token=` 直接打开页面」这条便捷入口，属已知取舍；在意的话在 nginx 侧把 `$request` 换成 `$uri` 记录。
- **`/api/services/{name}` 保留 viewer**：`env` 整段剔除、`webhook.secret` 打码，没有更多可泄的字段。
- **数据库不存 env**：`deploys` 表只有 id/服务/分支/状态/日志路径等，发布参数不进库，历史记录不会回显密钥。

### 17.4 本轮测试

`python -m unittest discover -s tests`：83 条通过（新增 5 条：静态树切换 3 条、docker 镜像可用性 2 条）。本地冒烟连发两次 + 回滚通过，`data/webdemo` 只剩当次产物，`.pre-rollback-*` 按 `keep_count` 稳定在 4 份。

冒烟脚本也顺手修了一处脆弱点：`keep_count` 小的服务连发两次后，上一版目录可能已被轮转，脚本原先固定取第一个非当前版本会误报失败；现在顺着列表最多试 3 个，遇到"版本目录已被轮转清理"就换下一个。

## 18. 第四轮自检与体验优化（2026-12-13）

这一轮先把第三轮留下的疑点逐条验证，再做一次"能跑挂在哪"的自检，最后补体验短板。

### 18.1 修掉的真实缺陷

| 问题 | 现象 | 处理 |
|---|---|---|
| 钉钉加签算法写反 | key 用了 `ts+"\n"+secret`、消息体为空（这是飞书算法）；钉钉只认 key=secret、待签名串 `ts+"\n"+secret`，配了 secret 的渠道必然 `errcode 310000` | 按官方示例改正，测试断言到具体签名值 |
| generic webhook 无分支被当删分支 | `deleted = ... or not branch`，只带 commit 的 CI 触发被静默忽略 | 只认 `deleted: true` 或全 0 commit；分支缺省时回落 `git.branch` 再走范围校验 |
| `/api/deploys/{id}/stream` 未知 id 挂连接 | SSE 永不发数据，浏览器标签一直转 | 前置查库，不存在直接 404 |
| `_backup` 秒级撞名 | 新增后立刻编辑，上一份 `services.local.yaml` 备份被覆盖 | 撞名补 `-1/-2`，再按份数轮转 |
| `local_doc` 遇到坏 YAML 抛 500 | 手抖改坏缩进，所有读配置的接口全 500，只能连服务器修 | 捕获 `YAMLError` → 422 并说明"先修好 services.local.yaml" |
| `client_ip` 无条件信 XFF | 直接打 9900 端口自带 XFF 可绕过 `allow_ips` | 只有直连方是回环（nginx）才采信 XFF |
| 通知对 4xx 也重试 | 地址写错白等两次超时 | 仅 5xx/408/429/网络异常重试 |
| favicon 404 | 每页多一条无意义错误 | 内联 SVG data URI |
| 前端只等"任务结束"才刷新 | 别人/webhook 触发时，停在旧页面的人看不到"正在发布" | meta 里比对 `engine_status + current_deploy_id + queue_len`，变化即刷新卡片/历史，新任务自动展开实时面板 |
| 命令无超时 | 卡死的 mvn/npm 永久占住唯一 worker | `build.timeout_sec`（默认 1800）；Windows 用 `taskkill /F /T` 连坐，Linux 走进程组 |
| 版本目录秒级碰撞 | 静态 skip 构建时同秒两次发布写进同一目录，原子切换失效 | 目录名追加发布号前 4 位 |
| 大日志整文件读入 | 几十 MB 日志拖垮进程与浏览器 | `/log` 与 SSE 回放都只取尾部（5000 行 / 2MB），并提示已截断 |
| 重启留僵尸任务 | 库里 `running` 永远不结束，界面挂着点不动的"进行中" | 启动时 `recover_interrupted()` 统一收尾为失败，步骤同步置失败 |
| 令牌无失败限速 | 爆破和审计表灌水无成本 | 同 IP 5 分钟 30 次失败锁 5 分钟（429 + Retry-After） |
| 依赖只有下限 | 重建环境可能被新大版本改行为 | 锁大版本上界（`fastapi<1.0` 等） |

### 18.2 体验优化

- 历史列表加**状态筛选**和**关键字搜索**（commit 前缀 / 操作人 / 触发方式 / 服务名），排查"某个提交发没发出去"不用翻页；搜索输入 300ms 去抖。
- ≤640px 时历史表改成**一行一张卡**：字段名取 `td[data-label]`，空字段不占位。改前手机上只能看到前 4 列，状态、commit、耗时、错误全被截在屏幕外。
- 日志接口、SSE 回放的截断提示统一为"（日志过长，仅显示/回放最后 5000 行）"。
- `deploy/nginx.conf.example` 补 `server_tokens off`、基础安全响应头、`/api/hooks/` 独立限速桶（30r/m）与 256k 体积上限。

### 18.3 本轮测试

`python -m unittest discover -s tests`：100 条通过（1 skip）。新增：执行器超时/失败码 3 条、日志尾部截断 3 条、重启清理 2 条、令牌限速 2 条、XFF 伪造 4 条、generic 缺分支 1 条、通知 4xx 不重试与钉钉签名 2 条。

本地冒烟（含连发两次 + 回滚）全通过；Playwright 实测：别人触发发布后 5 秒内页面自动展开实时面板并跑完；状态筛选"失败"命中 5 条、关键字 `3fabcd` 命中 1 条；390px 视口下历史变为卡片列表。

### 18.4 明确的下一步（按收益排序）

1. **不同服务并行、同服务串行**：目前全局单 worker，一个长构建阻塞全部服务。需要把队列改成按服务分道，前端队列面板按服务分组。
2. ~~**队列面板可见化**~~：第五轮已落地，见第 19 节。
3. **服务健康总览**：把各服务 healthcheck 的最近结果聚合成一屏，替代"进去点一遍"。
4. **发布审批门 / 定时发布 / 按服务授权**：多人协作时才需要，单人自用暂缓。
5. **变更预览**：发布前展示本次 `git log` 区间与变更文件数，确认"发的是什么"。

## 19. 第五轮：体验短板收口（2026-12-13）

按 `docs/ui-review.md` 的 P1/P2 清单逐项落地，并在自测时抓到一条真实接口缺陷。

### 19.1 修掉的缺陷

| 问题 | 现象 | 处理 |
|---|---|---|
| 历史关键字搜索必然 500 | `list_deploys` 的 `commit LIKE ?` 没加引号，`commit` 是 SQLite 保留字，带 `q` 参数就 `near "commit": syntax error` | 改为 `"commit" LIKE ?`；新增 `tests/test_history.py` 覆盖 commit / 服务名 / 无命中三种情况 |
| 所有提示条从来没显示过 | `#toast` 写死 `hidden` 属性，`toast()` 只改 `className`，`hidden` 的 `display:none` 一直压着 `.toast.show`，发布开始 / 取消失败 / 通知自检结果全看不到 | 去掉 `hidden`，交给 `.toast` 的 `opacity` + `pointer-events` 控制，补 `role=status aria-live=polite` |
| 时间筛选错开 8 小时 | 库里存 UTC 带 `+00:00`，前端传的是不带偏移的本地时间，字符串比较让"今天"从本地 08:00 才开始 | 前端统一传 `toISOString()`（Z 结尾）；后端 SQL 两边都套 `datetime()` 归一成 UTC 再比；`since/until` 改成 `datetime` 类型参数，传错直接 422 |
| 排队的任务只能等 | 顶栏只有"排队 N"数字，看不到是谁、等多久，也没法撤 | `/api/meta` 增加 `queue` 明细；顶栏 chip 点开面板，逐行显示位置 / 服务 / 分支 / 触发人 / 已等待，operator 可撤单 |
| 日志找报错靠肉眼 | 几千行里翻一处异常 | 实时面板加关键字筛选（250ms 去抖）+ 命中高亮 + "只看错误"开关 + `命中 x / y 行` 计数；切回全部时按原始行重绘，不丢内容 |
| 卡片看不出线上跑的是哪一版 | 要点「版本」才知道当前 commit，也不知道这次快慢 | `/api/services` 增加 `current`（最近一次成功发布，含回滚标记）与 `typical_ms`（近 5 次成功发布中位数）；卡片显示 `当前 6f52205 · 刚刚` 和 `490ms（通常 466ms）`，超中位数 1.8 倍且多 3 秒以上标红 |
| 历史只能"两步"筛失败 | 想看失败要先点下拉再选 | 工具栏加「仅看失败」chip，与状态下拉双向同步 |
| 历史不能按时间收窄 | 只剩今天的问题也要翻很多条 | `/api/deploys` 增加 `since` / `until`（闭区间，可与 `status`、`q` 叠加）；工具栏加「今天 / 近 7 天」，按本地时区换算 |
| 键盘用户进不去详情 | 历史行只绑了 click | 行加 `tabindex=0 role=button` + 回车/空格进详情 + 焦点环；抽屉焦点循环、Esc 关闭并把焦点还给原行、`role=dialog aria-modal` |
| 手机卡片偏高 | 单卡 230px+，一屏放不下两张 | 元信息从三列网格改成一行内联、间距收紧、版本两行并组，实测 390px 下 200px |
| 空态像说明书 | "暂无发布记录，触发一次发布后这里会出现结果" | 改成"还没有发布记录，点上面的「发布」试试" |

### 19.2 本轮测试

- `python -m unittest discover -s tests`：**106 条通过**（1 skip）。新增 `tests/test_history.py` 6 条：`since` / `since+until` 闭区间 / 与 `status`+`service` 叠加 / 无范围返回全部 / 关键字覆盖 commit 与服务名 / 东八区偏移边界归一到 UTC。
- 本地冒烟 `python tests\smoke_test.py`：连发两次入队 + 执行 + 回滚全通过。
- Playwright 实测（本机 9901）：
  - 卡片：`当前 6f522052 · 刚刚`、`490ms（通常 466ms）` 正常渲染。
  - 日志筛选：输入 `deploy` → 命中 3 行、4 处高亮；勾「只看错误」→ 成功发布 0 行。
  - 队列面板：造两条排队 → 面板两行、位置/触发人/等待秒数/撤销按钮齐全；390px 下面板贴边不溢出。
  - 历史：仅看失败 5 条且下拉同步为 failed；今天 20 条（共 49，分页生效）；键盘 Enter 开抽屉、Esc 关闭且焦点回到行；无命中显示新文案。
  - 移动端卡片高度 200.3px。

### 19.3 下一步

1. 按服务分道并行（全局并发 2），队列面板按服务分组。
2. 服务分组 / 按名称过滤，解决 15+ 服务的卡片墙。
3. 发布前变更预览（`git log` 区间 + 变更文件数）。
4. 日志筛选下沉到后端（`/log?grep=`），大日志不必全量渲染。

## 20. 第六轮：多客户端自测与移动端收口（2026-12-13）

产品没有原生 App，移动端就是同一套 H5（浏览器 / 微信内置浏览器 / 安卓 WebView / iOS 添加到主屏），所以这一轮按"内核 × 视口 × 设备描述 × 场景"四维展开，不只测桌面 Chrome。

### 20.1 覆盖面

| 维度 | 取值 |
|---|---|
| 内核 | Chromium（Edge 159）、Firefox 159、WebKit 27.2 |
| 视口 | 320 / 390 / 430 / 768 / 1024 / 1440 / 1920，另加 280 极窄 |
| 设备描述 | iPhone SE / 14 / 15 Pro Max、Pixel 7、Galaxy S9+、iPad Mini、iPad Pro 11（含横屏） |
| 场景 | 发布、日志筛选、成功回执、版本弹窗、回滚、断网、微信 UA、安卓 WebView UA、横屏 |

### 20.2 结果

- 三内核 × 7 视口 21 组全部通过；8 个设备描述 8/8 通过；补充场景 0 失败。
- 手机端（390px 触摸）完整主路径：点发布 → 填原因 → toast"发布已开始" → 日志筛选 `deploy` 命中 3/15 行 → 成功回执 → 版本弹窗 19 条 → 回滚成功。Chromium / Firefox / WebKit 三个内核各跑一遍，均 0 失败。
- 单测 112 条通过（新增 `tests/test_stream_offset.py` 6 条），接口冒烟全绿。

### 20.3 本轮缺陷

| 级别 | 问题 | 修法 |
|---|---|---|
| P0 | 320/390px 下历史工具栏（关键字、仅看失败、今天）被挤出屏幕，手机上看不到也点不到 | `.section-actions` 允许换行，≤640px 输入框独占一行、chip 收窄 |
| P0 | 发布过快时日志整段重复（15 行变 32 行） | `/stream` 增加 `offset`，前端回填多少行就跳过多少行 |
| P1 | 断网直接显示英文 `Failed to fetch` | 新增 `friendlyError()` 输出中文原因 |
| P1 | 可回滚版本全被清理时，弹窗一排灰按钮无解释 | 补空态说明并提示"重新发布一次即可恢复" |
| P2 | iOS 主屏打开缺少主题色与标题 | 补 `theme-color`、`apple-mobile-web-app-*`、`format-detection` |

### 20.4 下一步

1. 把 Playwright 三内核 + 设备矩阵固化成 `tests/ui_matrix.py`，纳入提交前自检。
2. 手机端历史列表加"加载更多"的骨架屏，弱网下不至于白屏等待。
3. 取消发布 / 回滚仍用原生 `confirm()`，与页面自定义弹窗风格不一致，可择机统一。

### 20.5 追加：服务过滤与分组（同日）

服务涨到 12 个后，卡片墙得靠肉眼一行行扫，这是"多服务规模化"里最容易做、收益也直接的一刀。

- **过滤**：列表区顶部加过滤框，匹配服务名 / 分组 / 描述，输入 150ms 去抖，Esc 一键清空；右侧显示「命中 / 总数」。纯前端过滤，不发请求，改字即出结果。
- **分组**：配置新增可选字段 `group`（≤40 字符，非字符串直接 422）。写了就按配置出现顺序加分组小标题（横跨整行，标题右带服务数），没写保持原平铺，不会给现有部署凭空多出一排"未分组"。
- **验证**：`tests/test_service_group.py` 6 条覆盖取值/去空格/超长/类型；Playwright 用假数据验证分组顺序、按名称/分组/描述过滤、计数、无命中提示、Esc 恢复、390px 过滤框独占一行且无横向溢出；真实 12 服务页面 320~1920 复跑仍全绿。

### 20.6 追加：发布前变更预览（同日）

发布确认弹窗原来只有分支和原因，"这次发了什么"要等构建跑完翻日志才知道。

- **接口**：`GET /api/services/{name}/preview?branch=`。远端最新提交用 `git ls-remote` 单独问；比对基准是 `last_success_commit`；本地浅克隆缺少基准提交时，按 sha 单独 `fetch --depth=1`，再不行尝试 `--deepen=100`。返回 `commit_count / commits(≤20) / files_changed / insertions / deletions / truncated / changed`，取不到就 `available:false + reason`。
- **交互**：点「发布」即开始算，显示"正在计算本次变更…"；结果写成一行"本次变更：1 个提交 · 改 2 个文件 (+2/-1)"，展开为提交列表（hash / 标题 / 作者 / 日期）。分支输入变化 300ms 去抖后重算，并用请求序号丢弃晚到的旧响应。与上次发布同提交时直接提示"不会带进新代码"。
- **验证**：`tests/test_preview.py` 6 条（提交与 shortstat、同提交、未知 base、超过 20 条截断、未配 git、远端不可达）；端到端用本地 bare 仓库跑"建服务 → 首发 → 推新提交 → 预览"，得到 1 个提交 / 2 文件 (+2/-1)；Playwright 在 1440 与 390 各验证一次摘要与提交列表，弹窗不越界。
