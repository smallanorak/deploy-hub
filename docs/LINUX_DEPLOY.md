# deploy-hub 云服务器部署手册（Ubuntu 通用版）

目标：把 deploy-hub 自托管到一台 Ubuntu 服务器，经 nginx 反代你的域名，
接入 jar 类服务（Maven 打 jar + systemd）与静态站点，并完成一次真实发布验证。

> 安全红线：本手册只写占位符。真实公网 IP、内网 MySQL 地址、域名、密码、令牌、密钥
> 一律放服务器上未跟踪的 `/opt/deploy-hub/.env` 与 `config/services.local.yaml`，绝不提交进仓库。
> 你手头的具体服务器/数据库/域名信息由部署时在服务器本地填写，不进版本库。

---

## 0. 前置核验（SSH 登录后执行）

本地用 paramiko / plink 登录，不要依赖 sshpass。登录后逐项核对：

```bash
whoami; lsb_release -a
docker --version; docker compose version
which nginx; nginx -v; systemctl is-active nginx
which certbot; certbot --version
which java; java -version          # 需要 JDK17
which mvn; mvn -version | head -1
git --version; git config --global --get user.name
ss -tlnp | head -20                # 确认 9900 未被占用
df -h /opt; free -h
```

缺失组件按需安装：

```bash
sudo apt update
sudo apt install -y nginx certbot python3-certbot-nginx openjdk-17-jdk-headless
# Maven（apt 版本偏旧，建议用官方解压到 /opt/apache-maven 并软链）
```

MySQL 若为托管内网实例，只在服务器/VPC 内可达，本地开发机连不上。从服务器验证连通
（地址替换为你的内网 MySQL）：

```bash
timeout 5 bash -c 'cat < /dev/tcp/<内网MySQL地址>/3306' && echo reachable
```

需要在云厂商侧确认：安全组放行 80/443（平台访问），9900 仅本机回环不必对外；
域名已备案且 A 记录指向服务器公网 IP。

---

## 1. 拉取平台代码并安装

```bash
sudo mkdir -p /opt/deploy-hub
sudo chown -R "$USER:$USER" /opt/deploy-hub
cd /opt/deploy-hub

# 服务器已有 github/gitee 登录态时直接 clone（GitHub 优先，Gitee 作镜像）
git clone <你的 deploy-hub GitHub 仓库地址> .
```

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
```

> systemd 单元里 `ExecStart` 建议改用 venv 解释器绝对路径（`.venv/bin/uvicorn`），见第 4 节。

## 2. 平台自身配置（不入库）

```bash
cp .env.example .env
cp config/services.yaml config/services.local.yaml   # 再按需覆盖
chmod 600 .env
```

编辑 `/opt/deploy-hub/.env`（600 权限）：

```ini
DEPLOY_HUB_TOKEN=<自己生成的长随机串，脚本 / CI 用，务必设置>
DEPLOY_HUB_HOST=127.0.0.1
DEPLOY_HUB_PORT=9900
# 可选：并发发布数，默认 1；调 2+ 后不同服务并行，同一服务仍串行
DEPLOY_HUB_MAX_PARALLEL=1

# 账号密码登录的首次种子：库里一个账号都没有时按下面三行建号，之后不再覆盖
DEPLOY_HUB_ADMIN_USER=admin
DEPLOY_HUB_ADMIN_PASSWORD=<自己生成的长随机串，登录后到页面改掉>
DEPLOY_HUB_DEV_USERS=dev1:<口令>,dev2:<口令>
```

账号种子只在首次启动（`hub_user` 表为空）时生效：配了就按配置建 1 个管理员 + N 个开发账户（`operator`）；`DEPLOY_HUB_ADMIN_PASSWORD` 留空则生成临时口令打到启动日志并置「必须改密」。角色、会话与口令策略见 [账号登录与用户管理](LOGIN.md)。`DEPLOY_HUB_TOKEN` 继续作为机器入口，角色等同 admin。

`config/services.local.yaml` 用于覆盖/补充真实服务（git 已 ignore），不要把密钥写进 `services.yaml`。

### 2.1 v0.2 新增配置（可选，不填保持单令牌模式）

```yaml
server:
  public_base_url: https://你的域名/hub   # 通知里拼详情链接，不填则用请求 Host 推断
  queue_max: 20                            # 发布队列上限，满了返回 429/503
  audit_keep_days: 90                      # 审计保留天数
  audit_keep_min: 2000                     # 审计保底条数

  # 多用户与角色：list 写法（推荐）或 dict 写法都可以
  users:
    - name: admin
      token: <长随机串>
      role: admin        # admin 全部权限
    - name: ops
      token: <长随机串>
      role: operator     # 可发布、取消、回滚
    - name: guest
      token: <长随机串>
      role: viewer       # 只读

  # 通知渠道（when 控制哪些事件推，别用 YAML 的 on:，会被解析成布尔值）
  notify_channels:
    - type: feishu
      url: https://open.feishu.cn/open-apis/bot/v2/hook/xxx
      secret: xxx
      when: [fail, rollback]
```

`DEPLOY_HUB_TOKEN` 仍保留，角色等同 admin，作为应急入口；配了 `users` 后每个人用自己的令牌登录，页面上会显示「名字 · 角色」。0.4.0 起人也可以直接用账号密码登录（见 [账号登录与用户管理](LOGIN.md)），令牌继续留给脚本与应急入口。

配好 `notify_channels` 后，别等第一次发布失败才知道地址写错：用 admin 令牌登录，点顶栏「通知自检」，它会逐个渠道发一条测试消息，列出是否送达、HTTP 码、耗时和失败原因（飞书/钉钉地址写错时 HTTP 仍是 200，只有响应体 `code` 非 0，自检会把这种情况判为失败）。命令行等价写法：

```bash
curl -X POST http://127.0.0.1:9900/api/notify/test \
  -H "Authorization: Bearer <admin 令牌>"
# 只看某一类渠道：?only=feishu,wecom
```

单个服务的自动发布（webhook）写在服务段里：

```yaml
services:
  - name: faq-platform
    webhook:
      enabled: true
      provider: github        # github / gitee / gitlab / generic
      secret: <与仓库侧一致的密钥>
      branch: main
      watch_paths: ["backend/**", "pom.xml"]
```

配好后在仓库侧填 `http://你的域名/hub/api/hooks/<服务名>`，GitHub 用 Secret 填 `secret`，Gitee/GitLab/generic 用 `X-Deploy-Token` 头。改动完成后 `POST /api/reload` 使配置生效（admin 权限）。

## 3. 数据库（托管 MySQL）

为每个 jar 服务各建独立库（密码含特殊字符时 shell 里用单引号包裹，避免 `!` 历史展开）：

```bash
mysql -h <内网MySQL地址> -P 3306 -u root -p
# 交互内执行（库名按你的服务命名）：
CREATE DATABASE faq_platform DEFAULT CHARSET utf8mb4 COLLATE utf8mb4_unicode_ci;
CREATE DATABASE liteerp     DEFAULT CHARSET utf8mb4 COLLATE utf8mb4_unicode_ci;
-- 可按需建独立账号，不要长期用 root 跑业务
```

连接串示例（放各服务自己的 env 文件，不放平台仓库）：

```
FAQ_DB_URL=jdbc:mysql://<内网MySQL地址>:3306/faq_platform?useSSL=false&serverTimezone=Asia/Shanghai
LITEERP_DB_URL=jdbc:mysql://<内网MySQL地址>:3306/liteerp?useSSL=false&serverTimezone=Asia/Shanghai
```

## 4. systemd 自托管平台

```bash
sudo cp deploy/deploy-hub.service /etc/systemd/system/deploy-hub.service
# 编辑 ExecStart 为 venv 解释器：
# ExecStart=/opt/deploy-hub/.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 9900
sudo systemctl daemon-reload
sudo systemctl enable --now deploy-hub
systemctl status deploy-hub
journalctl -u deploy-hub -f
```

本机自测：`curl -H "Authorization: Bearer <token>" http://127.0.0.1:9900/api/meta`。

探活（不需要令牌，可直接挂监控）：`curl http://127.0.0.1:9900/healthz`，返回 `status` / `disk_level` /
`running` / `queue_len` / `db_ok`。`db_ok=false` 时是 503，配合 systemd 或外部拨测能第一时间发现库不可用。

**资源上限**：单元里的 `MemoryMax` 是整个 cgroup 的上限，**包含它拉起的 mvn/npm 子进程**。Maven 构建默认
`MAVEN_OPTS=-Xmx700m`，所以 `max_parallel: 3` + 两个重构建并行时，1024M 会被打满并触发 cgroup OOM kill。
建议按机器给值：

| 机器内存 | `MemoryMax` | `max_parallel` | 说明 |
|---|---|---|---|
| 2G | 1024M | 1 | 只能串行，重构建 weight 2 |
| 3.7G（4C 小机） | 1536M | 3 | 一个重构建 + 一个轻任务并行；重构建同时只跑一个 |
| 8G+ | 2560M | 4 | 两个重构建也能并行 |

`MemoryMax` 超限时进程会被直接杀掉而不是变慢，所以宁可留余量，把并行度交给 `weight` 控制。

**单实例**：平台在 `data_dir/.deploy-hub.lock` 写 pid，重复启动会失败并打印持有者 pid；`kill -9` 后残留的锁
会在下次启动自动接管，不需要手工删锁文件。

## 5. nginx 反代 + HTTPS

```bash
sudo cp deploy/nginx.conf.example /etc/nginx/sites-available/deploy-hub
# 把 server_name 改成你的真实域名
sudo ln -sf /etc/nginx/sites-available/deploy-hub /etc/nginx/sites-enabled/
sudo nginx -t && sudo systemctl reload nginx
```

先跑通 80，再签证书：

```bash
sudo certbot --nginx -d your.domain.example
```

certbot 会自动追加 443 SSL 并把 80 跳转 HTTPS；务必保留 `proxy_buffering off`（SSE 实时日志依赖它）。

配套的加固已在样例里写好，复制时别删：

- `server_tokens off` 与 `X-Content-Type-Options` / `X-Frame-Options` / `Referrer-Policy` 三条安全头；
- `location /api/hooks/` 单独限速（30 次/分钟，burst 5）并限制请求体 256k，webhook 打不爆发布队列；
- 平台只监听 `127.0.0.1:9900`，不要直接把 9900 暴露到公网——`allow_ips`、`client_ip` 的采信规则都以"前面有 nginx"为前提。

**升级/重启注意**：进程被重启时，正在跑的发布会中断。平台启动会把库里残留的 `running`/`queued` 记录标成失败（错误信息"服务重启导致任务中断"），不会留下点不动的"进行中"。所以重启前先看一眼顶栏是否"引擎空闲"，有任务就等它跑完。

## 6. 接入服务

### 6.1 Spring Boot jar 服务（systemd）

以 faq-platform 为例：多模块 Maven，构建 `mvn -B -q -pl faq-platform-server -am clean package -DskipTests`，
产物 `faq-platform-server/target/faq-platform-server.jar`，端口 8080，
健康检查 `http://127.0.0.1:8080/actuator/health`。

- 准备单元 `/etc/systemd/system/faq-platform.service`（参考该仓库 `deploy/systemd/`），
  jar 落 `/opt/faq-platform/app.jar`，`EnvironmentFile=/etc/faq-platform/env`。
- `/etc/faq-platform/env`（600）填数据库连接串、各服务自己的 token/secret，生产默认凭据会被拒启动。
- 平台 `services.local.yaml` 中对应段已在 `services.yaml` 模板备好：git 地址、构建命令、产物路径、
  `keep_count`、`runtime: systemd`，按服务器实际微调。
- 构建命令默认 1800 秒硬超时（`build.timeout_sec`）：超时会杀掉整棵进程树并判失败，避免卡死的编译永久占住队列。
  冷启动首次拉全量依赖可能偏慢，按仓库体量调到 2400 也可。

### 6.2 第二个 jar 服务（liteerp）

多模块 Maven，构建 `mvn -B -DskipTests clean package`，产物 `lite-erp-server/target/lite-erp.jar`，端口 8080。

- 准备 `/etc/systemd/system/lite-erp.service` 与 `/etc/lite-erp/env`（600）：
  `SPRING_PROFILES_ACTIVE=prod`、数据库指向托管实例对应库、`LITEERP_JWT_SECRET`。
- 平台配置模板已备好，`runtime: systemd`，健康检查放宽到 200/302/401。

### 6.3 静态站点（xiushenji）

纯静态 H5（`index.html`、`core-*.js`、`store-db.js`、`constants-*.js`、`xiushenji-demo.html`），无需构建。
平台把匹配文件同步到 web_root，nginx 已在样例里配 `/xiushenji/` 别名。

```bash
sudo mkdir -p /var/www/xiushenji
sudo chown -R "$USER:$USER" /var/www/xiushenji
```

## 7. 真实发布验证

1. 浏览器打开平台域名 `http://域名/hub/`，输入令牌登录（配了 `users` 就用个人令牌）。
2. 先对静态站点点「发布」：观察 SSE 日志 checkout → build(skip) → deploy(同步) → healthcheck → cleanup。
3. 再对 jar 服务点「发布」：等待 Maven 构建（首次较慢）、拷包、systemctl restart、健康检查通过。
4. 连续点两个不同服务的「发布」，确认第二个进入队列（顶栏出现「队列 N」「排队中」），且串行执行、互不打断。
5. 服务卡片点「版本」，选一个历史版本「回滚」：应在数秒内完成（跳过 checkout/build），日志里只有 preflight → deploy → healthcheck → cleanup 四段。
6. 配了 webhook 的服务，往仓库推一次代码，确认自动发布被触发（历史里触发人显示 `webhook:github`）。
7. 顶栏「审计」能看到发布、回滚、改配置的记录；重复发布 2~3 次确认 `releases/<服务>/` 只保留 `keep_count` 份。
8. 配了通知渠道的话，点顶栏「通知自检」，确认目标群里真的收到了测试消息（收到即渠道可用）。

## 8. 故障排查

| 现象 | 排查 |
|---|---|
| 页面打开空白/401 | 令牌未带或过期；前端 localStorage 清 `dh_token` 重输 |
| 日志不滚动 | nginx 未关 `proxy_buffering`；检查 443 块是否继承 |
| 发布返回 202 但不动 | 看顶栏队列，前面有任务在执行；队列满会返回 429 |
| 发布 409 | 服务被禁用；或分支不在允许范围 |
| 回滚按钮不出现 | 该服务历史版本没有产物记录（artifact 为空，多为旧版本记录），重新发布一次即可 |
| 回滚按钮置灰标「镜像已清理」 | docker 服务的旧镜像已按 `keep_count` 轮转删除；重新发布一次产生新版本，或调大 `keep_count` |
| 静态站点更新后仍是旧内容 | copy 模式走「临时目录 + 两次 rename」，失败时线上保持旧版本；看日志里 `[static] 原目录留存为 ...` 是否出现，以及同级的 `.new-<ts>` 临时目录（会被下一轮 cleanup 清掉） |
| webhook 没触发 | 依次看：服务是否 `enabled`、`allow_ips`、secret 是否一致、分支与 `watch_paths` 是否匹配；返回体里 error 会写明原因 |
| webhook 401 | 签名/令牌不匹配；generic 用 `X-Deploy-Token`，GitHub 用 `X-Hub-Signature-256` |
| webhook 413 | 请求体超过 256KB（先看 `Content-Length` 直接拒，不会读进内存），检查推送的 payload 里是否塞了大文件/全量 diff |
| 编辑服务提示 403 | `/api/services/{name}/yaml` 限 admin：导出的 YAML 带 `webhook.secret`，operator/viewer 不给看，属预期行为 |
| 回滚快照越积越多 | 回滚会另存 `app.jar.pre-rollback.<ts>` 与 `<web_root>.pre-rollback-<ts>`，`cleanup` 阶段按 `keep_count` 一并轮转；若仍堆积，看日志里有没有 `[cleanup]` 报错 |
| systemctl restart 失败 | 平台进程是否有 sudo 免密；必要时给 deploy-hub 服务加 sudoers 白名单 |
| Maven 构建慢/失败 | 服务器内存、JDK17、仓库网络；可在 .env 配 Maven 镜像 |
| 健康检查超时 | 先 curl 本机端口确认服务真起来了；放宽 expect_status |
| MySQL 连不上 | 确认从服务器访问内网 MySQL，安全组/白名单放行 |
| 启动即退出，日志写「已有实例在运行（pid ...）」 | 上一个进程还活着（`ps -p <pid>`）。确认要替换时先 `systemctl stop deploy-hub`；pid 已死会自动接管，无需手工删锁 |
| 发布返回 507 | 磁盘剩余低于 `disk_block_gb`（默认 0.5G）；`df -h` 看数据盘，清理旧 releases/日志后再发 |
| 顶栏黄色横幅「磁盘剩余」/「内存占用」 | `degraded` 但可发布；按提示清磁盘或调 `max_parallel` / 服务 `weight`，或按上表提高 `MemoryMax` |
| `/healthz` 返回 503 | 数据库打不开，看 `db_error`；多为 SQLite 数据目录权限或磁盘满 |
| 日志面板提示「连接不稳定，正在重连」 | 正常自愈过程（1/2/4/8/8 秒退避）；持续不恢复会转成「每 3 秒补拉」，此时看 nginx 是否断流、平台是否重启 |
| 发布被中断后日志停在半截 | 平台重启会把残留任务标失败；重新发布即可，子进程已被清理不会残留 |

## 9. 双仓推送

代码在服务器（已有登录态）执行：

```bash
bash scripts/push-dual-remote.sh main
```

本地推送若缺 token，再向用户索取，不要把 token 写进任何文件。
