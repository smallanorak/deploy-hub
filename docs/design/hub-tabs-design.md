# deploy-hub 多 Tab 改版 · 详细设计（S3.2）

> 上游：`hub-tabs-product-design.md`（已 G3 确认，四个开放项按默认口径）。
> 阶段：S3.2 详细设计，技术侧产物；不含 PRD/产品规则复述。
> 范围：前端信息架构重组 + 角色名中文化；**不新增后端接口、不改数据结构、不改发布执行流程**。

## 一、总体设计

### 1. 技术选型（对齐基线，无新增依赖）

- 沿用现状：原生 HTML + 原生 JS（单 IIFE）+ 内联 CSS，无构建链、无外部字体/图标库。
- 不引入前端框架、图表库；Tab 显隐用 CSS class 控制，状态用现有 `state` 对象。

### 2. 现状结构（改造前）

`main.container` 内自上而下：概览条 `#overview` → 服务卡片 `#services-grid` → 进行中面板 `#active-section` → 历史表 `#history-table`。所有内容单页平铺，无分区导航。

### 3. 目标结构（改造后）

顶栏下方新增 **Tab 导航条**，主内容按四个 pane 分区：

| Tab（data-tab） | pane 容器 | 挂载的现有内容 | 新增内容 |
|---|---|---|---|
| `overview`（默认） | `#pane-overview` | 概览指标条 `#overview`；服务卡片网格 `#services-grid` | 服务健康版本一览复用卡片；近期失败区块；队列/执行中状态条 |
| `projects` | `#pane-projects` | 服务卡片网格 `#services-grid`（同一渲染）、搜索/新增按钮 | 与总览共用 `renderServices`，不重复渲染逻辑 |
| `runs` | `#pane-runs` | 历史表 `#history-table` 及筛选区 | 无新增数据，保留现有筛选/分页/抽屉 |
| `releases` | `#pane-releases` | 复用现有 releases 数据结构与回滚逻辑 | 按服务分组的版本产物视图（当前版本 + 历史成功版本 + 可回滚状态） |

- **进行中实时面板** `#active-section` 为全局浮层，不归属任何 pane：总览与记录 Tab 均可进入，关闭不影响远端执行。
- 弹窗/抽屉/命令面板/批量发布条/用户与通知弹窗均为全局浮层，不随 Tab 切换消失。

### 4. 部署与外部依赖

- 无部署形态变化；仍由现有 systemd 托管、nginx 反代 `/hub/`。
- 无新增外部依赖；结果页数据来自现有 releases 接口（见第二节）。

## 二、数据模型与接口契约

### 1. 数据模型

无变更：复用现有 `deploys`、`deploy_steps`、`audit_log` 表；不新增字段、不做迁移。

### 2. 复用接口对照（前端 → 后端，均已存在）

| 前端用途 | 接口 | 现有返回要点 |
|---|---|---|
| 服务卡片/健康/当前版本/最近结果 | `GET /api/services` | name/group/deploy_type/port/branch/health/current/last_deploy/recent/active |
| 总览指标（总数/落后/24h 失败/队列） | `GET /api/summary` | counts.total/behind/failures_24h/queue_len/max_parallel；services 同步状态 |
| 7 日成功率/P50/P95 | `GET /api/metrics?days=7` | total/success/failed/success_rate/p50_ms/p95_ms/services |
| 发布记录流水/筛选/分页 | `GET /api/deploys` | limit/service/status/q/since/until；行含 status/commit/duration_ms/error/started_at |
| 单条步骤与日志 | `GET /api/deploys/{id}`、`/log`、`/stream` | deploy_steps 明细、日志文本/流 |
| 某服务历史成功版本与可回滚状态 | `GET /api/services/{name}/releases` | deploy_type/rollback_supported/releases[]（commit/started_at/mode/is_current/available/artifact/id） |
| 队列与引擎状态 | `GET /api/meta`、`GET /api/queue` | current_deploy_id、running、queue、max_parallel |
| 当前身份与角色 | `GET /api/me` / `/api/meta` | user.name、user.role |

`available` 语义：`true` 表示该版本产物还在、可回滚；docker 按本地镜像存活判定，jar/static 按 `releases/<服务>/<artifact>` 目录存在性判定（`runner.py` 会用 `rotate_dirs` 按 `keep_count` 删除老目录）。`rollback_supported=false` 只出现在 `deploy_type` 不在 `jar/static/docker` 内的服务上，属新增类型时的前向兼容分支，页面此时只给说明、不给回滚按钮。

### 3. 结果页聚合方式

- 进入 `releases` Tab 时，按 `state.services` 逐个并发请求 `/api/services/{name}/releases`（现网服务数个位数，并发可接受）；失败按单服务降级，不阻断整页。
- 不新增后端聚合接口；若后续服务规模扩大，再在详细设计阶段补聚合端点。

### 4. 状态与失败处理

- 任务状态沿用现状：`success / failed / running / cancelled`；失败自动回滚逻辑不变。
- 仓库不可达：同步状态标 `unknown`，不计入落后/异常；健康探测 `degraded` 计入异常，`unknown` 单列。

## 三、逐功能实现设计

### F1 角色名中文化

- **落点**：`web/app.js`
- 新增角色中文映射（统一唯一来源，替换现有散落的 `u.role === "admin" ? "管理员" : "开发账户"`）：

  | role | 中文 |
  |---|---|
  | `admin` | 管理员 |
  | `operator` | 开发账户 |
  | `viewer` | 只读访客 |

- **身份 chip**：`state.user.name + " · " + ROLE_LABEL[role]`；`title` 提示改为 `当前身份：账号名（中文角色）`；chip 配色 class 仍按 `role-admin/operator/viewer` 保留，仅展示文本中文化。
- **用户管理表**：角色列改用同一映射；新增账号角色下拉选项文案同步中文（保留 option value 为英文 role 码提交后端）。
- **权限判断**：`canDo()` 角色等级逻辑不变；仅展示层中文化，不放宽任何权限。
- **边界**：未知 role 码兜底显示原值，不报错。

### F2 Tab 导航与分区切换

- **落点**：`web/index.html`、`web/app.js`、`web/style.css`
- `state` 新增 `currentTab`（默认 `"overview"`）；新增 `switchTab(name)`：切换 pane 显隐、更新导航高亮、按需触发对应数据加载（结果页首次进入拉取 releases）。
- 导航按钮 `data-tab` 点击调用 `switchTab`；初始 `init()` 落地 `overview`。
- 浏览器前进/后退不做路由同步（本期不引入 URL hash 状态；切换 Tab 不刷新页面）。

### F3 总览（overview）

- **指标卡**：复用现状 `#overview` 六个指标卡与点击行为，点击后跳转到对应 Tab 并设筛选：
  - 服务总数 → `projects`，清筛选；
  - 有更新 → `projects`，`onlyBehind`；
  - 异常 → `projects`，`onlyUnhealthy`；
  - 24h 失败 → `runs`，状态筛 `failed`；
  - 7 日成功率 → 打开现有指标弹窗；
  - 队列/额度 → 展开队列面板。
- **服务健康版本一览**：复用 `state.services` 与 `renderServices` 卡片；总览与项目列表共用同一渲染函数，不复制卡片模板。
- **近期失败**：从已加载记录中筛 `failed`，取前 N 条展示服务/commit/操作人/耗时/错误摘要，点击进详情抽屉；无失败显示空态文案。
- **队列与执行中**：沿用 `meta`/`queue` 数据与现有队列面板、进行中面板入口。

### F4 项目列表（projects）

- 现状服务卡片网格、搜索框、新增服务（管理员可见）、批量发布勾选条全部保留；筛选状态 `onlyBehind/onlyUnhealthy/serviceFilter` 与总览联动。
- 卡片操作（发布/历史版本回滚/配置/删除）沿用现状与现有权限显隐。

### F5 构建记录（runs）

- 现状历史表、筛选（服务/状态/今天/近 7 天/关键词/仅失败）、分页、详情抽屉（步骤 + 日志）全部保留。
- 行点击进详情抽屉；进行中行可看实时日志与取消。

### F6 构建结果（releases）

- **落点**：`web/app.js` 新增 `renderReleases()`；`web/index.html` 新增结果 pane 骨架；`web/style.css` 新增分组样式。
- 按服务分组渲染，每组：
  - 当前版本卡片：commit、产物标识、发布时间、发布模式（常规/回滚）、当前标识；
  - 历史成功版本行：commit、产物、时间、耗时、是否当前、产物是否可用；
  - 回滚按钮：当前版本/产物已清理/无操作权限时置灰；可用时复用现有 `rollbackTo(service, id)`。
- 不支持回滚的部署类型：组内标注类型不支持，不渲染回滚按钮。
- 产物已清理（`available === false`）：标注「产物已清理，不可回滚」，按钮置灰并带 title 说明。
- 空态：服务无成功发布时显示「尚无成功发布版本」。

## 四、前端交互落点（涉及前端）

- **复用**：现有卡片构建函数、记录行渲染、详情抽屉、releases 行渲染、回滚流程、发布弹窗、队列面板、命令面板均复用，不重写。
- **新增**：Tab 导航条、结果 pane 骨架、结果分组渲染、`switchTab` 与结果数据加载。
- **状态表现**：加载中沿用现有「加载中…」占位；空态沿用 `empty-hint`；错误态沿用 toast 与现有后端错误提示。
- **权限显隐**：新增服务/配置/删除/用户管理/审计/通知自检仅管理员；发布/回滚 operator 及以上；viewer 只读——沿用现状 `canDo`，不在视图层放开。
- **兼容范围**：桌面与 390px 窄屏；Tab 导航窄屏可横向滑动；卡片/表格降级规则沿用现状响应式。

## 五、非功能与安全

- **安全**：无新增接口、无新增输入落点；角色中文化仅展示层，鉴权/越权/输入校验沿用现状；令牌、口令不进前端展示。
- **性能**：结果页按服务并发拉取 releases，单服务失败降级；不增加高频轮询（summary 仍 60s、meta 5s）。
- **可观测**：沿用现有审计日志与 toast；结果页回滚动作仍写审计。
- **最小改动**：不动后端、不动发布执行、不动既有弹窗与抽屉逻辑；CSS 变量沿用现有设计令牌。

## 六、改动明细

### 新增文件
- 无新增后端文件。
- 设计产物：`docs/design/hub-tabs-wireframe.html`、`hub-tabs-prototype.html`（已落）；本文档 `hub-tabs-design.md`。

### 修改文件
| 文件 | 改动 |
|---|---|
| `web/index.html` | 新增 Tab 导航条；将概览条/服务列表/历史表/结果区包入对应 pane 骨架；新增结果 pane 容器 |
| `web/app.js` | `state.currentTab` 与 `ROLE_LABEL`；`switchTab()`；结果页 `renderReleases()` 与加载；概览指标卡点击切 Tab；chip/用户管理角色中文化；导航与结果区事件绑定 |
| `web/style.css` | Tab 导航条与 pane 显隐样式；结果分组/版本行样式；角色 badge 中文配色 class 保留 |

### 本期不动
- 后端 `app/*`、数据迁移、发布/回滚/健康检查/队列/通知/审计逻辑；现有后端测试与接口契约。

## 七、需求追溯表

| PRD/产品验收标准 | 产品设计点 | 详细设计功能点 | 用例编号 |
|---|---|---|---|
| 打开平台先看全局健康与风险，落地总览 | F3 总览 | 指标卡 + 服务一览 + 近期失败 + 队列；默认落地 overview | TC-01、TC-07、TC-08、TC-09、TC-10 |
| 按项目管理服务并发起发布 | F4 项目列表 | 复用卡片网格/搜索/发布/回滚/配置 | TC-11 |
| 按服务/状态/时间检索发布并看步骤日志 | F5 构建记录 | 复用历史表/筛选/分页/详情抽屉 | TC-12、TC-18 |
| 看清线上版本与历史成功版本、能否回滚 | F6 构建结果 | 按服务分组当前版本 + 历史版本 + 可回滚状态 + 回滚 | TC-13、TC-14、TC-15、TC-16 |
| 界面不出现英文角色码 | F1 角色中文化 | 统一 ROLE_LABEL；chip/用户管理/下拉中文，权限不变 | TC-02、TC-03、TC-04、TC-05、TC-06、TC-17 |
| 复杂交互配套示意与原型 | 产物 | wireframe.html / prototype.html 已落，主路径已实测 | — |

## 八、待确认/风险

- 结果页并发拉取 releases 的服务数若后续增长，需评估补后端聚合接口（当前个位数服务，不前置优化）。
- 本期不做 Tab 的 URL hash 路由同步；刷新后回到默认总览。
- 前端无单测框架，本期以浏览器主路径实测 + 现有后端测试回归为准；用例台账按门禁补 Excel 并逐条执行。
