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

## 四、文档分层：本地部署档案不入库（强约束，不可协商）

**规则**：记录真实服务器、目录、账号口令、密钥路径、端口占用、线上服务清单的部署档案，一律只放本地 `docs/LOCAL_DEPLOY.local.md`，**不上传 GitHub / Gitee，也不提交到任何分支**。

三重防线，缺一不可：

1. `.gitignore`：`*.local.md` 与 `docs/LOCAL_DEPLOY.local.md` 两条规则，未被跟踪的文件不会误入暂存区。
2. `.githooks/pre-commit`：提交前扫描暂存区，命中 `*.local.md`、`*LOCAL_DEPLOY*.md`、`.env`、`config/*.local.yaml` 直接 `exit 1` 拦下，`git add -f` 也过不去。克隆后执行一次 `git config core.hooksPath .githooks` 启用。
3. 提交前自查：`git ls-files | grep '\.local\.md'` 必须为空；`git check-ignore -v docs/LOCAL_DEPLOY.local.md` 必须命中 `.gitignore`。

细则：

- 新增同类本地文档一律沿用 `*.local.md` 后缀，不要起 `LOCAL_DEPLOY.md`、`DEPLOY_NOTES.md` 这类会被跟踪的名字。
- 需要对外说明部署方式时改公开版 `docs/LINUX_DEPLOY.md`（全占位符），并在 README 文档表登记；本地档案不进 README、不进 CHANGELOG、不进提交信息。
- 服务器上的真实值（令牌、数据库口令、账号）只写在服务器侧 600 权限的 env 文件里，本档案只记位置与取法，令牌本体不抄进文档。
- 除非用户当下明确要求“把这份发出去”，否则任何情况下都不要 `git add -f` 本地档案、也不要用 `--no-verify` 绕过上面的钩子。

## 五、发布

- 平台自身更新走 `hub-update`（拉 main、依赖有变才装、重启、带令牌健康检查），不要直接 `systemctl restart`。
- 双推：`git push origin main` 与 `git push gitee main`，两边保持同一提交。
- 发布后在页面上核对版本号、服务列表与发布历史，确认健康检查通过再收工。
