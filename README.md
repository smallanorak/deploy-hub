# deploy-hub

**轻量自托管发布平台：界面点一下 → 拉代码 → 构建 → 落包 → 重启 → 健康检查 → 失败回滚 → 清理旧版本。**

`Python 3.10+` · `FastAPI` · `SQLite` · `原生单页前端（无构建链）` · `MIT`

[![License](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![version](https://img.shields.io/badge/version-0.7.0-blue)](CHANGELOG.md)
[![Python](https://img.shields.io/badge/python-3.10%2B-3776ab)](requirements.txt)
[![Stars](https://img.shields.io/github/stars/smallanorak/deploy-hub?style=social)](https://github.com/smallanorak/deploy-hub/stargazers)

![控制台总览](docs/images/console-overview.png)

一台 4C 机器上跑着几个 Spring Boot jar、两个静态站，还有一两个 docker compose 服务。为此装 Jenkins 要维护 master/agent、给每个服务写一条 pipeline；上 ArgoCD 得先有 Kubernetes。真正需要的其实只有一件事：**点一下，把这次改动安全地换到线上，出问题能退回去，日志看得见。**

deploy-hub 只做这件事：单个 FastAPI 进程 + SQLite，子进程串行跑流水线，日志经 SSE 实时回显。不引入消息队列、不引入容器编排、不要求 Kubernetes，也不需要前端构建工具。

> 如果它替你省下了给五个服务各写一条 Jenkinsfile 的时间，欢迎点个 [Star](https://github.com/smallanorak/deploy-hub)，非常感谢。

## 界面

左侧四项导航，每个视图一张表，一行一个对象。

| 总览：先看哪里要动 | 服务列表：一行一个可发布目标 |
| --- | --- |
| ![总览](docs/images/console-overview.png) | ![服务列表](docs/images/console-services.png) |
| 发布记录：按天分组，可按服务 / 状态 / 今天 / 近 7 天筛 | 版本与回滚：按服务分组，当前线上置顶 |
| ![发布记录](docs/images/console-releases.png) | ![版本与回滚](docs/images/console-versions.png) |

窄视口（手机、窄窗口）下侧栏收成顶部导航，表格只留服务 / 健康 / 与远端 / 操作，操作列吸右不跟着横向滚动。

<img src="docs/images/console-narrow.png" width="380" alt="窄视口下的服务列表">

每一行先说清「线上是什么」：当前版本、最近一次结果与相对时间、与远端差几个提交。点「发布」先算一遍变更——几个提交、改了哪些文件、增删多少行，取不到就直说原因，不挡发布。

### 新增服务：不用写 YAML，按节点配流水线

点「新增服务」是两步：先填基本信息（名称、分组、端口、Git、分支、归档）与部署形态，再到节点编排器里按顺序摆节点——左边点一下就插到合法位置，右边实时给出生成的配置与校验结果。

| 第 1 步：基本信息与部署形态 | 第 2 步：节点编排，右侧实时校验 |
| --- | --- |
| ![基本信息](docs/images/console-new-service.png) | ![节点编排](docs/images/console-pipeline-editor.png) |

节点库 14 个：拉取代码、发布前预检、Maven / Gradle / 前端 / 自定义命令 / 跳过构建、部署 jar / 静态站 / 容器、健康检查、接口探活、结果通知、轮转历史产物。顺序规则由服务端把关（首节点必是拉取代码、部署节点有且只有一个、构建在部署之前、收尾在最后），问题带「第 N 个节点」定位。切部署形态会换掉默认流水线；老服务打开时按配置自动生成默认链，改动一次即落成显式节点。懂 YAML 的可以点「高级 YAML」直连文本模式，两种视图可来回切换。

v0.7 补上的三个节点按各自场景用：

- **Gradle 构建**：`./gradlew` 或系统 `gradle`，任务与超时可配，落库时同步成 `build.command`，老配置照旧可读；
- **接口探活**：部署后真实请求一次业务接口（方法、状态码、响应正文可断言），比健康检查更贴近用户视角；失败与健康检查走同一条回滚出口，静态站也会切回上一版本目录；
- **结果通知**：按 `on: always / success / failure` 在任务收尾时补发通知，节点执行阶段只登记、不抢发，失败结果也能发出去。

窄视口下三栏收成一列，节点卡片与生成配置上下排布：

<img src="docs/images/console-pipeline-narrow.png" width="380" alt="窄视口下的节点编排器">


## 为什么是它

| | deploy-hub | Jenkins | Drone / GitHub Actions | ArgoCD |
| --- | --- | --- | --- | --- |
| 依赖 | Python + SQLite | JVM + 一堆插件 | Runner + 镜像仓库 | Kubernetes |
| 接入一个服务 | YAML 里一段配置 | 写 Jenkinsfile + 建 job | 写 pipeline + Dockerfile | 写 manifest + 同步策略 |
| 部署目标 | jar/systemd、docker compose、静态目录 | 靠脚本自己写 | 主要面向容器 | 只面向 K8s |
| 失败回滚 | 内置（自动 + 任选历史版本重发） | 自己写 | 自己写 | 靠 Git 回退 |
| 日志 | SSE 实时、按阶段着色、可筛选 | 页面里翻 | 看 run 日志 | 看 pod 日志 |

适合：一台机器、5~30 个自研服务、希望发布过程能被人看懂的团队。
不适合：多集群 K8s 交付、需要矩阵构建与构建缓存的 CI、多团队隔离的构建平台——这些场景 Jenkins / ArgoCD 更合适。

## 快速开始

```powershell
pip install -r requirements.txt
copy .env.example .env
python -m uvicorn app.main:app --host 127.0.0.1 --port 9900
```

打开 `http://127.0.0.1:9900/`，配好 `config/services.yaml`（可入库模板）与 `config/services.local.yaml`（gitignored，放密钥与本机路径）后重启进程生效。仓库自带 `demo-static` 这类只同步静态文件的样例，可以先拿它跑通一次完整发布。

冒烟与单测（需先起 uvicorn）：

```powershell
python tests/smoke_test.py
python -m unittest tests.test_deploy_ops tests.test_queue_rollback -v
```

生产部署（systemd + nginx + HTTPS、多服务接入）见 [docs/LINUX_DEPLOY.md](docs/LINUX_DEPLOY.md)。

## 一次发布怎么跑

固定六段，任一段失败立即终止，后续不再执行：

| 阶段 | 做什么 | 失败后果 |
| --- | --- | --- |
| `checkout` | `ls-remote` 预读远端提交，fetch 后强制对齐 | 不会拿旧代码发布 |
| `preflight` | 目标目录可写、`app.jar` 属主、磁盘余量、systemd 单元存在性 | 1 秒内给出具体路径与修复命令 |
| `build` | 执行 `build.command`，产物必须存在 | 不触碰线上文件 |
| `deploy` | jar：备份旧包 → 原子替换 → `systemctl restart` | 旧包保留，可人工回退 |
| `healthcheck` | 按 `timeout_sec` / `interval_sec` 轮询 | 触发 `rollback` |
| `rollback` | 还原 `app.jar.bak.*` 并重启，再跑一次健康检查 | 步骤标红，日志写明备份文件名 |
| `cleanup` | 版本目录、`install_dir` 备份、静态 `*.legacy-*`、发布日志四处轮转 | 只影响磁盘占用 |

jar 写包用「同目录临时文件 + `os.replace`」，因此即使目标文件属主是 root、平台以普通用户运行，只要**目录**可写就能替换；目录不可写时预检直接报出 `发布目录不可写：/opt/apps/faq（检查属主与权限）`。

## 能力地图

| 能力 | 说明 |
| --- | --- |
| 三种部署形态 | `jar`（systemd / nohup）、`docker`（compose）、`static`（版本目录 + 原子软链，回滚零拷贝） |
| 服务配置化 | git 地址与分支、构建命令、产物路径、端口、保留份数、健康检查、分组、并发权重 |
| 节点化流水线 | 新增/编辑服务按节点配流水线（14 个内置节点，含 Gradle、接口探活、结果通知），顺序与参数由服务端校验，生成配置与 YAML 模式双向切换 |
| 队列与并发 | 默认单任务串行；`max_parallel` + `weight` 控制「重构建不同时跑」；同服务同提交去重；排队可撤销 |
| 自动发布 | GitHub / Gitee / GitLab / 通用 webhook，各自签名头、分支 glob、路径过滤、IP 白名单 |
| 预检与原子落包 | 权限、磁盘、systemd 单元、产物存在性先查；写包不留半包 |
| 回滚 | 健康检查失败自动回滚；也可从版本列表把任一历史版本直接重发（跳过 checkout/build） |
| 可观测 | SSE 实时日志（按阶段分色、关键字筛选、只看错误）、历史分页筛选、近 7 天成功率与 P50/P95 |
| 运维自保 | 磁盘水位（告警 / 拒绝发布）、内存提示、单实例锁、重启后残留任务自动标失败、命令硬超时 |
| 身份与审计 | `viewer` / `operator` / `admin` 三档令牌，操作与 webhook 全部落审计表，令牌爆破按 IP 限流 |

配置字段、webhook 接入、队列行为与全部 HTTP 接口见 **[docs/CONFIG_REFERENCE.md](docs/CONFIG_REFERENCE.md)**。

## 目录结构

```
app/      # main.py 路由/SSE、runner.py 队列与流水线、deployers.py 三形态部署、webhook.py、notify.py、cleanup.py
web/      # 原生 HTML/CSS/JS 单页，无框架无构建
config/   # services.yaml 模板（可入库）+ services.local.yaml（gitignored）
deploy/   # systemd / nginx 样例
docs/     # 部署手册、配置与接口参考、界面评估
tests/    # 全链路冒烟 + 轮转/队列/回滚/webhook 单测
```

## 安全边界

- `.env`、`config/services.local.yaml`、`data/`、`releases/`、`workspace/`、`*.log` 全部 gitignore，仓库里只出现占位符。
- 生产必须配置账号密码登录（`DEPLOY_HUB_ADMIN_PASSWORD` + `DEPLOY_HUB_DEV_USERS`）或 `server.users`，至少保留一条鉴权通道，并由 nginx 提供 HTTPS；`DEPLOY_HUB_TOKEN` 仍可用于脚本与 CI。
- 角色最小化：巡检/自动化发 `viewer`，日常发布用 `operator`（开发账户），改配置与管人才给 `admin`。
- webhook 入口不校验 Bearer，改用各家签名头 + 可选 `allow_ips`；未配 `secret` 时拒绝所有请求，不提供裸奔模式。
- 角色最小化：巡检/自动化发 `viewer`，日常发布用 `operator`，改配置才给 `admin`。
- 密钥一律写在服务器侧未跟踪文件；页面与接口回显时通知地址、webhook secret 都打码。
- 账号口令只存 PBKDF2-HMAC-SHA256 哈希，会话令牌只存 SHA-256，库泄露也拿不到可直接复用的凭据。

## 文档

| 文档 | 内容 |
| --- | --- |
| [配置与接口参考](docs/CONFIG_REFERENCE.md) | 服务字段、`server` 全局项、webhook 接入、队列与并发、API 一览 |
| [账号登录与用户管理](docs/LOGIN.md) | 账号密码登录、角色权限矩阵、初始化种子、会话与口令策略、常见运维 |
| [Linux 部署](docs/LINUX_DEPLOY.md) | Ubuntu systemd 自托管 9900、nginx 反代、certbot HTTPS、多服务接入 |
| [界面评估](docs/ui-review.md) | 交互评分、对标与改进清单 |
| [界面细化](docs/ui-refine-plan.md) | 设计令牌、状态色与响应式口径 |
| [可用性与稳定性](docs/usability-stability-plan.md) | 队列、回滚、日志链路的加固计划 |
| [产品对标](docs/product-benchmark-plan.md) | 与 Coolify / Vercel 的能力对照 |
| [CHANGELOG](CHANGELOG.md) | 版本变更 |

<div align="center">

**如果 deploy-hub 替你省下了搭一套发布流水线的时间，欢迎点个 Star；每一份认可都是继续维护下去的动力。**

[![Star](https://img.shields.io/github/stars/smallanorak/deploy-hub?style=social)](https://github.com/smallanorak/deploy-hub/stargazers)

</div>

## 许可

MIT，见 [LICENSE](LICENSE)。

## 联系与咨询

- 联系邮箱：[cxb_work@aliyun.com](mailto:cxb_work@aliyun.com)
- 可承接：软件定制、运维托管、生产问题排查
- 了解更多：[smallanorak.github.io](https://smallanorak.github.io/)

