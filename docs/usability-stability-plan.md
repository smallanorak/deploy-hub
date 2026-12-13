# deploy-hub 易用性与稳定性优化方案（2026-12-13）

> 依据：线上 `http://www.nohub.site/hub/` 实拍（1440 / 390）、`web/index.html`、`web/app.js`、
> `web/style.css`、`app/*.py` 现状代码。目标不是"做成 Jenkins"，而是在"单机自足、一个人维护"
> 的前提下，把**一眼看清状态、少点几下、出事能自愈**这三件事做扎实。

## 1. 现状评估（自评）

| 维度 | 分数 | 依据 |
|---|---|---|
| 信息架构 | 6/10 | 单页三块（服务 / 进行中 / 历史）层级清楚，但 12 个服务卡片占满首屏，历史被压到很下面；顶部没有"现在整体怎么样"的概览 |
| 决策信息 | 5/10 | 卡片有当前版本、最近一次结果、耗时对比，但**缺"落后远端几个提交"**——这是"要不要发"的唯一依据，现在必须点开发布弹窗才知道 |
| 操作效率 | 6/10 | 每张卡 4 个等权按钮（发布 / 版本 / 配置 / 编辑）；无批量发布、无失败重试；分组字段有了但界面只是标题，没有"发本组" |
| 移动端 | 5/10 | 390px 顶栏挤成三行（品牌 / 状态与按钮 / 令牌），首屏几乎全被顶栏和服务卡头部吃掉 |
| 视觉 | 7.5/10 | 设计令牌（字号 5 档、间距 4 倍数、状态色对比度）规整，浅色工程风统一；问题在信息密度与层级，不在配色 |
| 稳定性 | 6.5/10 | 有预检、原子落包、健康检查、自动回滚、重启自愈、命令超时、WAL、`Restart=always`；缺进程级探活、缺日志流重连、缺单实例锁、缺退出时清理子进程；`MemoryMax=1024M` 对并行构建偏紧 |
| 安全性 | 7.5/10 | Bearer + 三角色 + 失败限流 + 审计；`?token=` 写入 localStorage 后从地址栏抹掉，处理正确 |

**三个最痛的点**
1. **看不到"该不该发"**：卡片上没有 ahead/behind，必须点开发布弹窗才算一次变更。
2. **移动端顶栏不可用**：三行占掉 1/4 屏，令牌按钮还单独一行。
3. **故障恢复靠人**：日志流断了只写一行提示、进程被重启后子构建可能变孤儿、没有 `/healthz` 给外部探活。

## 2. 与主流平台对照：借什么、不借什么

| 平台 | 值得借 | 不照搬 |
|---|---|---|
| **Argo CD** | 每个应用一个**同步状态**（Synced / OutOfSync + ahead/behind 提交数）、点开看 diff、历史回滚 | K8s CRD / GitOps 控制器模型，本平台是"命令式发布" |
| **Vercel / Netlify** | 部署列表按状态聚合、日志实时流、一键 promote / rollback、"这次改了什么"摘要 | 每个 PR 一套预览环境的矩阵，单机场景成本过高 |
| **GitHub Actions** | 每个服务一排"最近 N 次结果"小方块、失败一键 re-run、run 详情阶段耗时 | YAML 工作流 DSL、runner 集群 |
| **GitLab CI** | 阶段可视化、manual job / 审批门禁、环境（environment）概念 | 完整 pipeline 语法与多 runner 调度 |
| **Coolify / Dokploy / Portainer** | 资源总览仪表盘、批量操作、容器/服务状态点、日志抽屉 | 全家桶式容器管理，会把"轻量"定位做没 |
| **Jenkins Blue Ocean** | 阶段视图（本平台 `steps` 已经是这个形状） | 插件生态与自由度过高带来的维护成本 |

结论：**状态优先级学 Argo CD，操作效率学 Vercel/GHA，界面克制学 Coolify**。

## 3. P0 稳定性（建议先做，约 1~1.5 天）

> 状态：**已落地**。`app/guard.py`（磁盘/内存/单实例锁）+ `/healthz` + 日志增量重连 + 顶栏水位横幅；
> 单测 `tests/test_guard.py`、`tests/test_healthz.py`，本地 e2e 用 `tests/fixtures/slow_build.py` 的慢构建服务验证断线续传。

### P0-1 平台自身探活 `/healthz`
- 现状：只有 `/` 返回页面，外部监控（Uptime Kuma / 云监控 / systemd watchdog）无法判断"进程活着但队列卡死"。
- 做法：`GET /healthz` 返回 `{status, version, uptime_sec, running, queue_len, max_parallel, disk_free_gb, db_ok}`；
  `db_ok` 用一次 `SELECT 1`；磁盘低于阈值时 `status=degraded`。
- 验收：`curl /healthz` 200；停掉 DB 文件权限后返回 503 + 原因。
- 改动：`app/main.py`（一个路由 + 复用 `settings`/`runner`/`shutil.disk_usage`）。
- 落地：免令牌；`db_ok=false` 返回 503；`status` 取 `ok/degraded/blocked`，字段含 `disk_level`、`mem_*`、`db_error`。

### P0-2 日志流自动重连
- 现状：`streamDeploy()` 基于 `fetch + ReadableStream`（为了带 Bearer 头），断线后只 `appendLog("[stream] 日志流中断")`，
  之后靠 3 秒轮询更新状态，日志要等任务结束才整段重刷。
- 做法：断开后指数退避重连（1s / 2s / 4s / 8s，最多 5 次），带 `offset=<已渲染行数>` 去重；
  仍失败则降级为"每 3 秒拉 `/log?offset`"并在日志头显示"实时日志已断开，改为轮询"。
- 验收：发布中 `Ctrl+C` 断网 5 秒再恢复，日志继续增量、不重复、不缺行。
- 落地：`followStream()` + `startLogPolling()`；`/log` 支持 `offset` 并回 `X-Log-Total/X-Log-Offset`；
  实测首次流被 abort 后按 offset 7→8 续传，27 行无重复，任务正常收尾。

### P0-3 进程退出清理 + 单实例锁
- 现状：重启时启动自愈会把 `running/queued` 标失败，但**子进程（mvn/java）可能继续跑**，
  继续往 `releases/<svc>` 写产物；两个实例同时起会抢同一个 SQLite 与 workspace。
- 做法：
  - `executor` 记录当前子进程 pgid，`SIGTERM` 时先终止再落库（错误信息"平台重启，任务已终止"）；
  - `data/.lock` 写 pid，启动时检测存活进程，已存在则拒绝启动并打印持有者 pid；
  - 启动自愈时顺带清理 `workspace/*/.deploy-hub-tmp-*` 残留。
- 验收：发布 Maven 服务中途 `systemctl restart`，旧 mvn 进程消失、任务标"重启终止"、再次启动不冲突。
- 落地：`executor` 的 `_ACTIVE` 登记 + `terminate_all()` 在 lifespan 退出时调用；锁文件 `data_dir/.deploy-hub.lock`，
  Linux 用 `os.kill(pid,0)`、Windows 用 `OpenProcess` 判活；实测第二个实例启动即报"已有实例在运行（pid …）"。

### P0-4 磁盘水位提示
- 现状：预检只按"新包 3 倍"判断，长期 releases + 日志增长没有全局视图。
- 做法：`/healthz` 与顶栏都显示剩余空间；低于 2GB 顶栏出现黄色条，低于 500MB 红色并拒绝新发布（429）。
- 验收：手工造大文件触发阈值，顶栏提示、发布被拒时错误文案说清原因。
- 落地：阈值走 `disk_warn_gb` / `disk_block_gb`（支持环境变量覆盖）；拒绝发布返回 **507**（容量不足语义比 429 准），
  webhook 与手动发布同一处拦截；顶栏 `#sys-banner` 按 `warnings` 渲染，窄屏取消 sticky 避免盖住首屏。

### P0-5 内存水位（并行发布后的真实风险）
- 事实：线上单元 `MemoryMax=1024M`（cgroup 含子进程），空闲 `MemoryCurrent≈124M`；faq-platform 的
  Maven 命令本身带 `MAVEN_OPTS=-Xmx700m`。开并行后"一个重构建 + 一个轻任务"同时在 1G 上限里跑，
  **有被 cgroup OOM 杀掉的概率**（近 7 天 journal 还没有 OOM 记录，属于"没触发但有余量不足"）。
- 做法：`MemoryMax` 提到 1800M（机器 3.7G，另有 Java 服务常驻），或统一把构建 `-Xmx` 压到 600m；
  `/healthz` 返回 `mem_used_mb / mem_max_mb`，超过 80% 顶栏黄条；启动时读一次 cgroup OOM 计数用于排查。
- 验收：并发跑 faq-platform + 一个静态服务，`memory.max_used` 有记录、无 OOM kill。
- 落地：内存优先读 cgroup v2（systemd `MemoryMax` 就是它），回落 `/proc/meminfo`，Windows 用
  `GlobalMemoryStatusEx`；超过 `memory_warn_pct`（默认 80）顶栏提示。`MemoryMax` 实际调到 **1536M**：
  机器 3.7G 上还常驻 5 个 Java 服务，1800M 会把压力转成 swap；并发安全主要靠 `max_parallel: 3` +
  重构建 `weight: 2` 保证"同一时间只有一个 Maven"，上限只做兜底。

## 4. P1 易用性（约 2~3 天）

### P1-1 顶部概览条（学 Argo CD / Vercel）
- 状态：**已落地**。`GET /api/summary` 提供 `counts{total,behind,unknown,current,running,queue_len,max_parallel,failures_24h}`；
  前端 `#overview` 四个数字可点：服务数（清筛选）/ 有更新（只看落后）/ 24h 失败（历史切到失败）/ 队列（刷新 meta）。
- 前端每 60 秒拉一次概览，后端另有 60 秒缓存；`generated_at` 显示「更新于 …」。
一行四个数字，可点击筛选：
`12 个服务 · 3 个落后远端 · 24h 失败 1 · 队列 0/额度 3`
- 数据：`/api/services` 增加 `ahead`（见 P1-2），失败数由 `/api/deploys` 统计或新加 `/api/summary`。
- 价值：打开页面 1 秒内知道"有没有事"。

### P1-2 卡片"同步状态"（最高性价比）
- 状态：**已落地**。`preview.sync_state()` + `/api/summary`；卡片徽标顺序按「该不该现在发」排：
  发布中 > 落后 N / 有新提交 > 远端不可读 > 上次失败 > 已最新 > 未发布。
- `count_between()` 用 `merge-base --is-ancestor` + `rev-list --count`，浅克隆时逐级 `--deepen=50` 最多三次；
  仍算不出就返回 `None`，前端写「有新提交」而不是编一个数字。
- 卡片标题右侧状态点 + 文案：`已最新` / `落后 2 个提交` / `远端不可读` / `发布中` / `上次失败`。
- 实现：复用 `app/preview.py` 的 `remote_head()`，新增 `GET /api/summary`（一次返回所有服务的 ahead/behind，
  每组 60 秒缓存，并发上限 3，避免 12 个服务同时打远端被限流）；失败按服务降级为"未知"，不阻塞页面。
- 交互：`落后 N` 可点，直接打开发布弹窗（已带变更预览）；`已最新` 点击提示"与上次发布同一提交"。
- 验收：线上推一个提交后 60 秒内卡片变"落后 1 个提交"；断网时显示"未知"而不是报错弹窗。

### P1-3 卡片信息减法 + 历史小方块
- 状态：**已落地**。端口/分支/保留压成一行 `card-facts`；新增 `recent`（最近 10 次）小方块；
  按钮收敛为「发布」+「更多 ▾」（版本/配置/编辑收进 `details` 菜单，原生展开，不需要 JS 定位）。
- 去掉"端口 / 分支 / 保留"三列常驻（移进"更多"或 title），把位置让给：
  - 最近 10 次发布结果小方块（绿/红/灰，悬停显示时间与耗时，GHA 风格）；
  - 中位耗时 + 本次耗时（已有，保留）。
- 按钮从 4 个减到 2 个：`发布` + `更多 ▾`（版本 / 配置 / 复制 YAML / 删除）。

### P1-4 发布弹窗补"影响面"
- 状态：**已落地**。`preview.summarize()` 增加 `files: [{status,path}]`（`git diff --name-status`，
  最多 `MAX_FILES=20`，超出置 `files_truncated`；`core.quotepath=false` 保证中文路径可读）；弹窗渲染
  A/M/D/R/C/T 彩色 chip 与路径，只铺 6 条，其余给「共 N 个文件，这里列前 6 个」。
- 提交列表在弹窗里只列最近 3 条 + 「还有 N 个提交」，避免几十个提交把弹窗撑高；完整记录仍在详情抽屉。
- `/api/services` 补 `healthcheck{url,expect_status,timeout_sec,interval_sec}`，弹窗显示健康检查地址、
  期望码、超时，未配置时提示"发布后不会自动回滚"。
- 参考耗时取 `typical_ms`（近 5 次成功中位数），显示为"参考耗时 25.0s"。
- 验收：本地 `preview-git`（临时 git 裸库）实测「1 个提交 · 改 2 个文件」+ `修改 a.txt` / `新增 c.txt`
  + 「健康检查 http://127.0.0.1:8123/（期望 200，超时 3s） · 参考耗时 3.5s」；单测 `tests/test_preview_detail.py` 3 条。

### P1-5 历史页可操作
- 状态：**已落地**。历史表按天分组，组头「今天 / 昨天 / MM-DD + N 条 · 失败 N · 成功 N」。
- 失败行行内「重试」：同服务同分支同提交再入队，reason 写「重试 <id 前 6 位>」，重复提交按 `duplicate` 提示；
  行内「复制」复制错误摘要（http 页面 clipboard 不可用时 textarea 兜底）。
- 详情抽屉头部「复制日志尾部」，复制最后 100 行。
- 验收：本地点「复制」→ toast「错误摘要已复制」；抽屉复制 → 「已复制日志最后 18 行」；重试按钮只对失败行出现。

### P1-6 移动端顶栏收敛
- 状态：**已落地**。≤640px 顶栏两行内完成：品牌 + 引擎状态 + `☰`；审计 / 通知自检 / 身份 / 令牌进入
  `#topbar-more` 浮层（点空白或 Esc 关闭），当前发布 ID 在窄屏隐藏（实时面板里仍有）。
- 桌面端 `#topbar-more` 用 `display: contents` 铺开成一行，不改变原有布局。
- 队列面板仍为顶栏下拉（`max-width: calc(100vw - 24px)`），未改成底部 sheet——实测 390px 下可用，
  改成 sheet 需要独立遮罩与滚动锁，收益不足。
- 验收：1440 / 1024 / 768 无 ☰ 且顶栏 56px 一行；390 顶栏 75px 两行，菜单展开 180×156、点外部关闭。

### P1-7 批量与分组
- 状态：**已落地**（分组此前已有 `group` 小标题）。operator 勾选卡片复选框（只读账号不渲染）；
  底部浮条「已选 N 个 · 清空 · 逐个发布」，逐个 POST 入队，统计成功 / 跳过（正在发布）/ 失败；
  失败项保留勾选方便重试。勾选状态存在 `state.picked`，列表刷新不丢。
- 未做「发布本组」按钮：批量勾选已覆盖同一分组场景，单独加按钮会让卡片头部再长一个控件。
- 验收：勾选 demo-static + preview-git → toast「已排入队列 2 个」，浮条消失、两张卡片进入发布流程。

### P1-8 弹窗不超出视口
- 状态：**已落地**。`#reason-modal` 在 43+ 提交 / 175 文件这类极端内容下会把「发布原因」和「确认发布」顶到视口外，
  截图实测 1366×768 下按钮整块不可见。
- 做法：`.modal` 加 `max-height: calc(100vh - 32px)` 且内部滚动兜底；`.preview` 自己限高
  `min(38vh, 340px)` 内部滚动，变更再多也不推高整个弹窗；文件 chip 的深路径只显示末尾两段
  （`…/docs/ARCHITECTURE.md`），完整路径放 `title`，一个 chip 不再独占半行。
- 验收：线上 lite-erp（落后 39 提交）弹窗在 1440×800 / 1440×900 / 1366×768 / 390×844 下
  按钮栏底边 725 / 793 / 703 / 755，均在视口内；预览块高度 304 / 340 / 292 / 321，内容溢出时块内滚动。

## 5. P2 进阶（3~5 天，按需）

| 项 | 说明 | 成本 |
|---|---|---|
| 命令面板 `Ctrl/⌘+K` | 跳服务、触发发布、查历史、切筛选 · **已落地** | 1d |
| 轻量指标 | 7 日成功率、P50/P95 耗时 · **已落地**（`/api/metrics?days=N` + 概览条「7 日成功率」） | 1.5d |
| 日志后端过滤 | `/api/deploys/{id}/log?grep=&tail=`，大日志不全量渲染 | 0.5d |

**明确不做**：多环境矩阵（dev/staging/prod 一套配置）、K8s/Argo 级 manifest diff、Kafka/Redis 队列、
深色主题（此前已评估收益低）。

**2026-12-13 决定不做审批门禁与冻结窗口**：部署流程就是部署流程——operator 点发布即入队，
不再插一道 admin 确认，也不按时间段拦住。出问题靠队列串行、健康检查自动回滚和「重试」兜，
不靠前置审批。这条是产品取向，不是暂缓项，后续不再评估。

## 6. 建议节奏

1. **第一批（P0 全部）**：探活、日志重连、退出清理 + 单实例锁、磁盘水位。目标"半夜重启也不留烂摊子"。
2. **第二批（P1-1/2/3）**：概览条 + 同步状态 + 卡片减法。目标"打开就知道该不该发"。
3. **第三批（P1-4/5/6/7）**：弹窗影响面、历史可操作、移动端、批量。**已落地**。
4. P2 视使用频率再定；命令面板与轻量指标**已落地**，审批门禁 / 冻结窗口**明确不做**，只剩日志后端过滤待定。

每批都按现有工程习惯走：单测覆盖纯函数（ahead 解析、重连退避、锁文件判定）→ 本地 e2e →
gitee 推送 → 服务器 `git reset --hard` + 重启 → 线上 Playwright 复验。