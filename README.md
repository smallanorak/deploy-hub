# deploy-hub

轻量级自托管发布平台：FastAPI 后端 + 无构建链原生单页前端。替代 Jenkins / Drone / ArgoCD 这类重型 CI，
面向「界面点一下 → git 拉代码 → 构建 → 部署 → 健康检查 → 轮转清理旧版本」的定制流水线。

不引入消息队列、不引入容器编排、不要求 Kubernetes；平台与目标服务同机执行，子进程串行跑流水线，
日志经 SSE 实时回显，发布记录落 SQLite。

## 特性

- **三种部署形态**：`jar`（systemd / nohup 裸跑）、`docker`（docker compose）、`static`（静态文件同步到 web_root）。
- **服务配置化**：git 地址/分支、构建命令、产物路径、部署形态、端口、保留份数、健康检查全部在 `config/services.yaml` 声明。
- **串行流水线**：checkout → preflight → build → deploy → healthcheck →（rollback）→ cleanup，全局一把锁，同时只跑一个发布；支持取消。
- **发布前预检**：构建之前先查目标目录是否可写、systemd 单元是否存在、磁盘余量是否够新包的三倍，权限/路径问题 1 秒内暴露，不用等构建完才失败。
- **原子落包**：jar 先写同目录临时文件再 `os.replace`，不会出现「写了 20MB 的半包」；属主异常时给出可直接执行的 `chown` 提示。
- **失败自动回滚**：健康检查不通过时，用上一版 `app.jar.bak.*` 还原并重启，回滚结果单独记一条 `rollback` 步骤。
- **实时日志**：SSE 逐行回显；历史任务先回放全量日志再收尾。日志按阶段分隔着色，`[error]`/`[stderr]` 单独标色，详情抽屉看历史日志与实时面板同一套着色。
- **发布记录**：SQLite 存发布主表 + 步骤表，日志全文写 `data/logs/<id>.log`；历史列表按 20 条分页，「加载更多」增量拉取（`limit` + `offset`）。
- **前端设计令牌**：颜色、字号、间距、圆角、状态色统一收在 `web/style.css` 的 `:root`，状态色全部满足 WCAG AA 4.5:1，详见 `docs/ui-refine-plan.md`。
- **版本轮转**：jar/static 按目录保留最近 N 份；`install_dir` 里的 `app.jar.bak.*` 按 `keep_count` 轮转；symlink 切换留下的 `*.legacy-*` 实体目录同样按 `keep_count` 清理；docker 镜像按标签保留最近 N 个；发布日志按天数清理（默认 14 天，至少留 50 份）。
- **结果通知**：配置 `server.notify_webhook` 后，发布结束推送一条 JSON（服务名、状态、commit、耗时、错误），默认只推失败，`notify_on: all` 可改成全量；推送失败只写日志，不影响发布。
- **可选 Bearer 令牌**：设置 `DEPLOY_HUB_TOKEN` 后所有 API 与页面请求需带 `Authorization: Bearer <token>`。
- **远程执行预留**：`app/executor.py` 定义了 `Executor` 抽象，本机 `LocalExecutor` 已实现，`RemoteSshExecutor` 占位待扩展，本期不启用。

## 目录结构

```
deploy-hub/
├── app/
│   ├── main.py        # FastAPI 路由、SSE、静态首页
│   ├── settings.py    # .env + services.yaml + services.local.yaml 深合并
│   ├── db.py          # SQLite：deploys / deploy_steps，日志写文件
│   ├── events.py      # 按 deploy_id 内存广播
│   ├── executor.py    # Executor ABC + LocalExecutor（SSH 预留）
│   ├── runner.py      # 流水线编排、全局串行锁、取消
│   ├── deployers.py   # jar / docker / static 部署 + 预检 + 健康检查 + 回滚
│   ├── notify.py      # 发布结果 webhook 通知
│   └── cleanup.py     # 目录/备份/日志/legacy 轮转、docker 镜像轮转
├── web/               # 原生 HTML/CSS/JS 单页，无框架无构建
├── config/
│   ├── services.yaml        # 可入库的服务模板（禁止写密钥）
│   └── services.local.yaml  # gitignored，本机/服务器覆盖与密钥
├── deploy/            # systemd / nginx 样例
├── scripts/           # 双仓推送脚本
├── docs/LINUX_DEPLOY.md  # 云服务器部署手册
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
python tests/smoke_test.py          # 全链路：触发、并发拒绝、日志回放、串行
python -m unittest tests.test_deploy_ops -v   # 备份轮转、原子替换、日志清理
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
| `jar.runtime` | `systemd` / `nohup` / `none` |
| `jar.install_dir` | systemd 形态落包目录，平台只拷包并 `systemctl restart` |
| `jar.service_name` | systemd 单元名；环境变量与 JAVA_OPTS 由单元的 EnvironmentFile 管理 |
| `docker.up_command` | `docker compose -f ... up -d --build` |
| `docker.image_patterns` | 镜像轮转匹配前缀，如 `faq/server:*` |
| `static.source_dir` / `static.include` / `static.web_root` | 静态拷贝规则与目标目录 |
| `healthcheck.url` | 留空跳过；`expect_status` 可单值或列表 |
| `keep_count` | 保留最近 N 份版本/镜像 |
| `enabled` | `false` 时前端与 API 拒绝触发 |

> systemd 形态说明：平台负责「拷新 jar 到 install_dir/app.jar + 重启单元」，数据库连接串、密钥、
> JAVA_OPTS 由该服务自己的 systemd 单元 EnvironmentFile（如 `/etc/faq-platform/env`）提供，平台不代填。

服务端全局项（`server` 段，`services.local.yaml` 可覆盖）：

| 字段 | 默认 | 说明 |
|---|---|---|
| `data_dir` / `workspace_dir` / `releases_dir` | `./data` 等 | 记录库、git 工作区、版本归档目录 |
| `log_keep_days` | `14` | 发布日志保留天数 |
| `log_keep_min` | `50` | 无论多旧，至少保留最近这么多份日志 |
| `notify_webhook` | 空 | 发布结果推送地址，留空即关闭 |
| `notify_on` | `failure` | `failure`=只推失败/取消；`all`=全部；`off`=关闭 |

`notify_webhook` 收到的报文：

```json
{"source":"deploy-hub","event":"deployed","service":"faq-platform","deploy_id":"d6f48c03f43f",
 "status":"success","branch":"main","commit":"f053e427...","duration_ms":182340,"error":null}
```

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
| `cleanup` | 版本目录、`install_dir` 备份、`*.legacy-*` 静态目录、发布日志四处轮转 | 只影响磁盘占用 |

jar 形态写包时用的是「同目录临时文件 + `os.replace`」，所以即使目标文件属主是 root、平台以普通用户运行，
只要**目录**可写就能替换；目录也不可写时，预检阶段会直接给出：

```
发布前检查未通过：发布目录不可写：/opt/apps/faq（检查属主与权限）
```

需要人工修复时按提示执行 `sudo chown -R $(id -un):$(id -gn) /opt/apps/faq` 即可，不必每次都 chown 单个 jar。

## API 一览

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/meta` | 版本、引擎状态、当前发布、是否鉴权 |
| GET | `/api/services` | 服务列表（含最近一次发布） |
| GET | `/api/services/{name}` | 单个服务完整配置（剔除 env） |
| GET | `/api/services/{name}/branches?refresh=false` | 远端分支列表（60 秒缓存，失败回落到默认分支） |
| POST | `/api/services/{name}/deploy` | 触发发布，body `{"reason":"手动触发","branch":"develop"}`；`branch` 可省略（默认 main）；忙/禁用返回 409，分支名非法返回 422 |
| POST | `/api/deploys/{id}/cancel` | 取消进行中任务 |
| GET | `/api/deploys?limit=20&offset=0&service=` | 历史记录，按开始时间倒序分页；`limit` 上限 200 |
| GET | `/api/deploys/{id}` | 发布详情 + 步骤时间线 |
| GET | `/api/deploys/{id}/log` | 全量日志纯文本 |
| GET | `/api/deploys/{id}/stream` | SSE：`line` / `commit` / `done` / `failed` |

设置令牌后，所有请求带 `Authorization: Bearer <token>`；前端令牌存 `localStorage`（key `dh_token`）。
页面支持 `?token=<token>` 直达登录：前端读取后写入 `localStorage` 并从地址栏抹掉。已保存令牌时顶栏只显示「令牌」按钮，点开才出现输入框；接口返回 401 时输入框自动展开。

### 分支选择

- `git.branch` 是服务的**默认分支**，不填按 `main` 处理。
- 发布弹窗里分支是文本输入框，默认填服务配置的分支，可改成 `develop`、`release/0.2.x` 等任意分支；选择的取值随发布记录落库，历史列表和详情里都能看到当次用的分支。
- 拉取前先用 `git ls-remote --heads` 预检：远端没有该分支就直接失败终止，不执行 clone/build，避免拿旧代码发出去。
- 分支名只允许 `字母/数字/._/-`，用于阻止把用户输入直接拼进 shell 命令。

## 安全边界

- `.env`、`config/services.local.yaml`、`data/`、`releases/`、`workspace/`、`*.log` 均已 gitignore，禁止入库。
- 仓库内只允许出现占位符，真实密码、密钥、服务器地址一律走服务器侧未跟踪文件。
- 生产务必设置 `DEPLOY_HUB_TOKEN`，并由 nginx 提供 HTTPS。

## 部署

见 [`docs/LINUX_DEPLOY.md`](docs/LINUX_DEPLOY.md)（Ubuntu：systemd 自托管 9900、nginx 反代域名、certbot HTTPS、多服务接入）。
