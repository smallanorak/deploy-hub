# N4 构建缓存 · 详细设计

> 对应 backlog：N4　日期：2026-12-27　版本：v0.3.4。
> 范围：为构建阶段的依赖目录提供服务级缓存，按锁文件哈希判定命中/失效，支持一键关闭复现脏构建；不改发布流水线编排、不引入制品仓库。

## 1. 目标与背景

线上 5 个 Maven jar 每次全量 `mvn clean package`，4 个前端每次 `npm ci` + `vite build`，典型构建 16~31 秒。当前工作区每次 checkout 执行 `git clean -fdx -e .git`，workdir 内的 `node_modules` 每次被清空，`npm ci` 需重新下载依赖并解压；单机 3.7G 内存下重构建还受并发 weight 限制。

本次为 workdir 内可再生的依赖目录提供服务级缓存：构建前还原、成功后回写，按锁文件内容哈希判定缓存是否仍有效，从而省掉重复的依赖下载与解压成本。

## 2. 现状摸底结论

| 类别 | 条目 | 构建命令要点 | 依赖目录现状 |
|---|---|---|---|
| Maven jar | lite-erp、faq-platform、xiushenji-server、tcm-clinic、reading-platform | `mvn clean package -DskipTests` | 本地仓库全局 `~/.m2/repository`（315M），多服务已天然共享，含 `settings.xml` mirror/凭证 |
| npm 前端 | liteerp-web、tcm-clinic-web、faq-console、reading-admin | `npm ci --registry=npmmirror && npm run build / vite build` | `node_modules` 在 workdir 内，每次被 `git clean` 清空；下载缓存全局 `~/.npm`（139M） |
| 静态跳过 | xiushenji-h5、tcm-clinic-miniprogram、reading-app | `build.skip: true` | 无构建，不参与缓存 |

- checkout 链路：`fetch --depth 1` → `reset --hard FETCH_HEAD` → `clean -fdx -e .git`，workdir 内未跟踪目录会被清掉。
- 静态产物按 `static.include` glob 拷贝，`node_modules` 不在 include 内，不会进入版本目录；jar 只拷 `artifact` 单文件。缓存目录放在 workdir 之外，symlink/实体均不影响产物归集。
- 现有 cleanup 只轮转版本产物、日志、备份包与 docker 镜像，不管理构建依赖目录。

## 3. 配置字段

挂在服务清单的 `build` 段，均为可选，缺省保持现状行为。

| 字段 | 类型 | 缺省 | 说明 |
|---|---|---|---|
| `cache_dirs` | list[str] | `[]` | 相对 `build.workdir` 的待缓存目录路径列表，如 `["node_modules"]`；空列表表示不启用缓存 |
| `cache_disable` | bool | `false` | `true` 时本次发布跳过还原与回写，用于复现干净构建 / 排障 |

口径约束：
- `cache_dirs` 条目必须是相对 workdir 的普通子路径：拒绝绝对路径、拒绝含 `..` 的越界路径；校验失败在配置加载阶段报错。
- `cache_disable` 必须为布尔，缺省按 `false`。
- 归档条目、`build.skip: true` 的条目不触发缓存还原/回写。

## 4. 缓存模型

### 4.1 目录布局

缓存根：`settings.workspace_dir / ".cache" / <服务名> / <slug>`。

- `<slug>`：把缓存相对路径里的 `/`、`.` 替换为 `_`，如 `node_modules` → `node_modules`，`web/console/node_modules` → `web_console_node_modules`。
- 缓存实体目录内除被缓存的依赖目录外，另存 `.lock-hash` 文件，记录本次缓存对应的锁文件哈希前 12 位。

### 4.2 锁文件与哈希

- 在 `build.workdir` 及其一级子目录内查找锁文件：`package-lock.json`、`npm-shrinkwrap.json`、`yarn.lock`、`pnpm-lock.yaml`。
- 读取命中文件内容拼接后算 SHA256；多文件时按路径排序后拼接，保证顺序稳定。
- 无任何锁文件时哈希为空串：退化为按缓存目录存在性使用，不做强失效判定。

### 4.3 构建前还原（prepare）

对 `cache_dirs` 中每个相对路径 `rel`：

1. `cache_disable=true` 或 `cache_dirs` 为空：记日志跳过，不做文件操作。
2. 缓存实体不存在：记「无可用缓存，全新构建 `<rel>`」，记为 miss。
3. 实体存在但 `.lock-hash` 与当前锁哈希不一致：清空缓存实体，记「锁文件变化，缓存失效重建 `<rel>`」，记为 miss。
4. 哈希一致：把缓存实体 `copytree` 还原到 `workdir/rel`，记「还原 `<rel>`（命中 lock=`<前12位>`）」，记为 hit。

### 4.4 构建成功后回写（persist）

构建命令成功结束后调用：

- disabled 状态：跳过，不回写。
- hit 还原：缓存实体已是最新，仅刷新 `.lock-hash`。
- miss：把 `workdir/rel` 复制回缓存实体，写入 `.lock-hash`。
- `workdir/rel` 不存在：跳过该条目（依赖目录未生成）。

构建失败或被取消时**不调用 persist**，保留上一份可用缓存，不用半成品覆盖。

### 4.5 缓存清理（prune）

在既有 cleanup 阶段追加：

- 删除已不在当前服务清单中的服务名对应的整个缓存目录（孤儿缓存）。
- 现存服务的缓存只保留当前一份，不做多版本轮转；缓存体积随锁变化自然重建。
- 不清理全局 `~/.m2`、`~/.npm` 目录（属平台进程用户的全局共享状态，不在本服务边界内）。

## 5. 后端设计

### 5.1 新模块 `app/build_cache.py`

纯函数集合，输入 workdir、cache_root、build 配置与 log 回调，便于临时目录单测：

- `prepare(build: dict, workdir: Path, cache_root: Path, log) -> dict`：返回每个条目的状态（`hit` / `miss` / `disabled`）与命中哈希。
- `persist(build: dict, workdir: Path, cache_root: Path, log) -> None`：成功后回写。
- `prune(cache_root: Path, service_names: set[str], log) -> int`：清孤儿缓存，返回删除条目数。
- 内部：`_lock_hash(workdir) -> str`、`_slug(rel) -> str`、`_safe_rel(rel) -> Path`（越界校验）。

### 5.2 编排接入（`app/runner.py`）

- `_build`：执行构建命令前调 `prepare`，命令成功结束后调 `persist`；失败路径维持现有异常上抛，不回写。
- cleanup 阶段（`_execute` 既有轮转步骤）追加 `prune(workspace_dir/.cache, 现存服务名, log)`。
- 回滚路径不走 build，不触发缓存操作。

### 5.3 配置校验（`app/service_store.py`）

- `cache_dirs` 必须为字符串列表；逐条做相对路径与越界校验。
- `cache_disable` 必须为布尔；非法取值抛 `ConfigError`。

## 6. 落点文件

| 文件 | 改动 |
|---|---|
| `app/build_cache.py` | 新增：prepare / persist / prune、锁哈希、slug 与越界校验 |
| `app/runner.py` | `_build` 接入还原与回写；cleanup 阶段追加缓存孤儿清理 |
| `app/service_store.py` | `cache_dirs` / `cache_disable` 类型与越界校验 |
| `config/services.yaml` | 模板注释与前端示例 `cache_dirs` 口径 |
| `docs/CONFIG_REFERENCE.md` | 缓存字段说明与失效/关闭口径 |
| `tests/test_build_cache.py` | 命中还原、miss 全新、锁变化失效、disable 跳过、越界拒绝、孤儿清理单测 |

## 7. 验收要点

1. 配置 `cache_dirs` 的前端：锁未变时命中还原 `node_modules`，日志标注命中 lock；首次或失效后全新构建并回写缓存。
2. 锁文件内容变化后，下次构建自动判定失效、重建缓存。
3. `cache_disable: true` 时不还原、不回写，可复现干净构建。
4. 缓存孤儿目录在 cleanup 阶段被清理；现存服务缓存保留当前一份。
5. 未配置 `cache_dirs` 的服务（含全部 Maven jar、静态跳过条目）行为与现状完全一致，零回归。
6. 单测覆盖：hit 还原、miss 回写、锁失配、disable 跳过、越界路径拒绝、prune 清孤儿。

## 8. 边界与不做

- 不缓存 Maven 本地仓库：维持全局 `~/.m2` 共享，不迁移其 mirror/凭证到服务级缓存。
- 不做跨服务共享缓存、不做缓存远程分发或制品仓库；不引入依赖代理。
- 不改 `npm ci` / `mvn` 命令本身，不锁定版本镜像源策略。
- 不清理全局 `~/.m2`、`~/.npm`、`~/.cache`；不统计缓存命中率到概览指标（本期仅在发布日志可辨）。
