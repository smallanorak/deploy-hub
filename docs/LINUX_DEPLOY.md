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
DEPLOY_HUB_TOKEN=<自己生成的长随机串，务必设置>
DEPLOY_HUB_HOST=127.0.0.1
DEPLOY_HUB_PORT=9900
```

`config/services.local.yaml` 用于覆盖/补充真实服务（git 已 ignore），不要把密钥写进 `services.yaml`。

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

1. 浏览器打开平台域名，输入令牌登录。
2. 先对静态站点点「发布」：观察 SSE 日志 checkout → build(skip) → deploy(同步) → healthcheck → cleanup。
3. 再对 jar 服务点「发布」：等待 Maven 构建（首次较慢）、拷包、systemctl restart、健康检查通过。
4. 重复发布 2~3 次，确认 `releases/<服务>/` 只保留 `keep_count` 份，旧目录被清理。
5. 历史记录页可回看每次发布的步骤时间线与全量日志。

## 8. 故障排查

| 现象 | 排查 |
|---|---|
| 页面打开空白/401 | 令牌未带或过期；前端 localStorage 清 `dh_token` 重输 |
| 日志不滚动 | nginx 未关 `proxy_buffering`；检查 443 块是否继承 |
| 发布 409 | 已有任务在跑，等结束或取消 |
| systemctl restart 失败 | 平台进程是否有 sudo 免密；必要时给 deploy-hub 服务加 sudoers 白名单 |
| Maven 构建慢/失败 | 服务器内存、JDK17、仓库网络；可在 .env 配 Maven 镜像 |
| 健康检查超时 | 先 curl 本机端口确认服务真起来了；放宽 expect_status |
| MySQL 连不上 | 确认从服务器访问内网 MySQL，安全组/白名单放行 |

## 9. 双仓推送

代码在服务器（已有登录态）执行：

```bash
bash scripts/push-dual-remote.sh main
```

本地推送若缺 token，再向用户索取，不要把 token 写进任何文件。
