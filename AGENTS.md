# deploy-hub 工程约定

面向参与本仓库的人与 AI 协作：写代码、跑测试、改文档、发布版本时按这里的约定来。

## 一、技术与形态

- 后端 Python 3.12+ / FastAPI + SQLite，前端是 `web/` 下的原生 HTML/CSS/JS 单页，无框架、无构建链。
- 一个进程管所有事：服务清单、发布队列、日志流、审计、通知；不引入 Jenkins/ArgoCD 这类重型依赖。
- 目录：`app/`（后端）、`web/`（前端）、`config/`（服务清单模板）、`tests/`（单测与冒烟）、`docs/`（文档）、`deploy/`（systemd 与 nginx 样例）。

## 二、改完必须自查

```bash
python -m unittest discover -s tests -p "test_*.py"   # 全量单测，必须全绿
python -m uvicorn app.main:app --host 127.0.0.1 --port 9900  # 手工冒烟
```

- 新增/修改行为要同时补单测，不允许“先提交后补测试”，也不允许为了让测试变绿放宽断言。
- 版本号三处必须一致：`app/__init__.py` 的 `__version__`、README 的 version badge、`CHANGELOG.md` 顶部新条目。
- 提交信息用 conventional 前缀 + 平实动宾中文（如 `feat(auth): 增加账号密码登录与用户管理`），不用口号与引号噱头。

## 三、敏感信息纪律

- 真实口令、令牌、密钥、服务器地址绝不进仓库与文档：`DEPLOY_HUB_TOKEN`、`server.users[].token`、数据库口令、各服务 env 都只写在服务器侧未跟踪文件里。
- 公开文档（`README.md`、`docs/LINUX_DEPLOY.md`、`docs/CONFIG_REFERENCE.md`、`docs/LOGIN.md`）只写占位符与做法，不给真实值。
- 页面与接口回显时，通知地址、webhook secret 一律打码。
- 演示账号口令属于可公开的样例值时，可以写进公开文档；一旦与生产环境同源，就必须按真实凭据处理。

## 四、文档分层：本地部署档案不入库

- 记录真实服务器、目录、账号口令、密钥路径、线上服务清单的部署档案，统一放本地文件 `docs/LOCAL_DEPLOY.local.md`。
- 约定：**本地部署档案不上传 GitHub / Gitee**。`.gitignore` 用 `*.local.md` 与 `docs/LOCAL_DEPLOY.local.md` 两条规则拦住它，`git status` 里不应出现任何 `*.local.md`。
- 新增同类本地文档一律沿用 `*.local.md` 后缀，不要起 `LOCAL_DEPLOY.md` 这类会被跟踪的名字。
- 需要对外说明部署方式时，改公开版 `docs/LINUX_DEPLOY.md`（脱敏），并在 README 的文档表里登记；本地档案不进 README。
- 提交前自查：`git ls-files | grep '\.local\.md'` 必须为空。

## 五、发布

- 平台自身更新走 `hub-update`（拉 main、依赖有变才装、重启、带令牌健康检查），不要直接 `systemctl restart`。
- 双推：`git push origin main` 与 `git push gitee main`，两边保持同一提交。
- 发布后在页面上核对版本号、服务列表与发布历史，确认健康检查通过再收工。
