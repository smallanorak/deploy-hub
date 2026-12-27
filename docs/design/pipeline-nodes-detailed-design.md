# 发布流水线节点化配置 · 详细设计

> 版本：v0.6 设计稿
> 日期：2026-12-27
> 上游产物：[pipeline-nodes-product-design.md](pipeline-nodes-product-design.md)、[pipeline-nodes-prototype.html](pipeline-nodes-prototype.html)
> 状态：待评审。评审通过后按本文落地（S4 开发与自测）。

## 1. 改动范围总览

| 层 | 文件 | 动作 |
| --- | --- | --- |
| 节点目录与校验 | `app/pipeline.py`（新增） | 节点目录、参数 schema、`normalize_stages()`、`validate_stages()`、`stages_yaml()`、`default_stages()`、`deploy_type_of()` |
| 服务配置校验 | `app/service_store.py` | `validate()` 里接 `pipeline.validate_stages()`；`parse_text()` 支持表单载荷；保存时把 `stages` 与旧字段同步 |
| 执行 | `app/runner.py` | `_run_deploy` 从硬编码链改为按 `stages` 分派；步骤名映射回六个固定 step |
| 接口 | `app/main.py` | 新增 `GET /api/pipeline/catalog`、`POST /api/pipeline/preview`；`POST/PUT /api/services` 支持 `{service: {...}}` |
| 前端 | `web/app.js`、`web/index.html`、`web/console.css` | 服务弹窗改三步向导，新增节点编排器、YAML 预览、校验面板；服务详情抽屉加「发布流水线」 |
| 测试 | `tests/test_pipeline_stages.py`（新增）、`tests/test_service_store.py`（补） | 目录完整性、默认生成、顺序规则、参数校验、分派 |
| 文档 | `README.md`、`CHANGELOG.md` | 新能力一段 + 截图 |

## 2. 数据模型

### 2.1 落盘结构

服务配置新增一个可选字段 `stages`，其余字段语义不变。

```yaml
stages:                       # 可选；缺省时由部署形态生成默认链
  - type: source.checkout     # 节点类型，必须在节点目录内
    params: {}                # 节点参数；缺省即用 schema 默认值
  - type: build.maven
    params: {goals: "clean package -DskipTests", jdk: "21"}
```

约束：

- `stages` 是**有序数组**，顺序即执行顺序；
- `params` 的 key 必须在 schema 里，未列出的 key 视为错误（防止手写 YAML 拼错字段名却静默生效）；
- 节点 `type` 不允许出现目录外的值，包括 `shell`、`run` 这类任意脚本节点；
- 落盘时保留 `deploy_type`，由 `deploy.*` 节点回填，用于列表展示、筛选、回滚路径判断。

### 2.2 节点目录（代码内常量）

```python
NODE_CATALOG: dict[str, NodeSpec] = {
    "source.checkout": NodeSpec(cat="源码", zone="first", step="checkout", params=[]),
    "check.preflight": NodeSpec(cat="校验", zone="pre", step="preflight", params=[]),
    "build.maven": NodeSpec(cat="构建", zone="build", step="build", params=[
        Param("goals", "构建目标", default="clean package -DskipTests", required=True, wide=True),
        Param("jdk", "JDK", default="21", enum=("8", "11", "17", "21")),
    ]),
    "build.npm": NodeSpec(...),
    "build.command": NodeSpec(repeatable=True, params=[
        Param("command", "命令", required=True, max_len=500),
        Param("timeout_sec", "超时（秒）", default="1800", kind="int", min=30, max=7200),
    ]),
    "build.skip": NodeSpec(...),
    "deploy.jar": NodeSpec(zone="deploy", step="deploy", deploy_type="jar", params=[
        Param("runtime", "托管方式", default="systemd", enum=("systemd", "nohup", "none")),
        Param("service_name", "unit / 进程名", required_when=lambda p: p.get("runtime") == "systemd"),
        Param("artifact", "产物路径", required=True),
        Param("port", "端口", kind="int", min=0, max=65535),
        Param("start_timeout", "启动超时（秒）", default="60", kind="int", min=5, max=600),
    ]),
    "deploy.static": NodeSpec(...),
    "deploy.docker": NodeSpec(...),
    "check.health": NodeSpec(zone="post", step="healthcheck", params=[
        Param("url", "探活地址", required=False, pattern=r"^https?://"),
        Param("expect_status", "期望状态码", default="200", kind="int"),
        Param("timeout_sec", "单次超时（秒）", default="90", kind="int"),
        Param("retries", "重试次数", default="3", kind="int", min=0, max=10),
    ]),
    "housekeeping.rotate": NodeSpec(zone="last", step="cleanup", params=[
        Param("keep_count", "保留份数", default="5", kind="int", min=1, max=50),
    ]),
}
```

`zone` 只影响插入位置与顺序校验，`step` 用于把节点映射到既有的六个步骤位（`checkout / preflight / build / deploy / healthcheck / cleanup`），历史记录与前端步骤条因此不用迁移。

### 2.3 默认流水线

`default_stages(service)` 依据 `deploy_type` 与既有字段生成：

| 形态 | 默认链 |
| --- | --- |
| jar | `source.checkout → check.preflight → build.maven（build.skip 则 build.skip）→ deploy.jar → check.health（有 healthcheck.url）→ housekeeping.rotate` |
| static | `source.checkout → check.preflight → build.npm → deploy.static → check.health（有 url）→ housekeeping.rotate` |
| docker | `source.checkout → check.preflight →（build 存在且未 skip 时 build.command）→ deploy.docker → check.health（有 url）→ housekeeping.rotate` |

节点参数取值优先级：`stages` 显式参数 > 旧字段（`build.artifact` / `jar.service_name` / `static.web_root` / `healthcheck.url` / `keep_count`）> schema 默认值。

### 2.4 兼容与迁移

- 读路径：`normalize_stages(svc)` 无论配置有没有 `stages` 都返回一条完整可执行序列；`svc["_effective_stages"]` 只在接口返回里出现，不落盘。
- 写路径：表单保存时把 `stages` 显式写入 YAML，同时用 `sync_legacy_fields(svc)` 把 `build / jar / static / docker / healthcheck / keep_count` 刷成节点参数的值，避免两处不一致。
- 老 YAML 直接编辑（高级模式）：不强制加 `stages`，行为与今天完全一致。

## 3. 校验规则

`validate_stages(stages, deploy_type)` 返回 `list[Problem]`，`Problem = {level: error|warn, index: int|None, field: str|None, message: str}`。

错误（拒保存）：

1. 空序列；首个节点不是 `source.checkout`；
2. 部署节点数量 ≠ 1；部署节点类型与 `deploy_type` 不一致；
3. `zone=build` 的节点出现在部署节点之后；`check.health` 出现在部署节点之前；`zone=last` 的节点不在最后一位；
4. 未知 `type`、未知 `params` key；
5. 必填参数为空；`int` 参数非数字或越界；`enum` 参数越界；`pattern` 不匹配；
6. 非 `repeatable` 节点重复出现。

警告（可保存）：

- 没有 `check.health`：`「未配置健康检查，发布失败不会自动回滚」`；
- 没有 `check.preflight`；
- 没有 `housekeeping.rotate` 且 `keep_count` 未设：默认 5 份。

路径类参数（`artifact`、`source_dir`、`web_root`）沿用 `cache_dirs` 的做法拒绝绝对路径与 `..`；`web_root` 例外（站点目录本来就是绝对路径），改为只拒绝 `..`。

## 4. 执行改造

```python
async def _run_deploy(self, deploy_id, service, ctx, log, exec_sync, cancel):
    stages = pipeline.normalize_stages(service)
    for stage in stages:
        spec = pipeline.NODE_CATALOG[stage["type"]]
        handler = HANDLERS[stage["type"]]
        await handler(self, deploy_id, service, stage, ctx, log, exec_sync, cancel)
    db.set_artifact(deploy_id, ctx.state.get("artifact") or ctx.version_dir.name)
    return commit
```

`HANDLERS` 全部包住现有实现，不改底层行为：

| 节点 | handler | 复用 |
| --- | --- | --- |
| `source.checkout` | `_h_checkout` | `self._checkout()` + 提交号对比告警 + `events.publish("commit")` |
| `check.preflight` | `_h_preflight` | `self._preflight()` |
| `build.maven` / `build.npm` / `build.command` / `build.skip` | `_h_build` | `self._build()`，命令由节点参数拼装后传入 |
| `deploy.jar` / `deploy.static` / `deploy.docker` | `_h_deploy` | `self._deploy_stage()`，部署参数以节点 `params` 覆盖服务字段 |
| `check.health` | `_h_health` | `self._health_stage()` |
| `housekeeping.rotate` | `_h_rotate` | `rotate_dirs()` |

要点：

- `db.add_step()` 的 step 名仍用 `spec.step`，同一 step 出现多次时（`build.command` 重复）追加序号后缀 `build-2`，前端步骤条只认前缀；
- 部署节点把 `params` 覆盖到 service 副本上再调 `_deploy_stage()`，避免改动全局 settings 里的服务对象；
- 回滚路径 `_run_rollback()` 不动，仍跳过 `source.checkout` 与构建。

## 5. 接口契约

### 5.1 `GET /api/pipeline/catalog`（viewer+）

```json
{
  "catalog": [
    {"type": "build.maven", "cat": "构建", "label": "Maven 构建", "zone": "build",
     "repeatable": false, "deploy_type": null,
     "params": [{"key": "goals", "label": "构建目标", "kind": "str", "required": true,
                 "default": "clean package -DskipTests", "enum": null, "wide": true}]}
  ],
  "defaults": {"jar": ["source.checkout", "..."], "static": ["..."], "docker": ["..."]},
  "p1": [{"type": "notify.result", "label": "结果通知"}]
}
```

### 5.2 `POST /api/pipeline/preview`（operator+）

请求 `{"service": {...}, "stages": [...]}`，返回：

```json
{"ok": false, "problems": [{"level": "error", "index": 3, "field": "artifact",
  "message": "第 4 个节点 · 产物路径 不能为空"}],
 "yaml": "- name: lite-erp\n  deploy_type: jar\n  stages:\n  - type: ...\n",
 "effective": [...]}
```

### 5.3 服务写入

- `POST /api/services`：body 支持两种形态，二选一：
  - `{"yaml": "..."}`（兼容旧前端/脚本）；
  - `{"service": {...}, "stages": [...]}`（表单载荷）。
- `PUT /api/services/{name}` 同上。
- 校验失败返回 400，`detail` 为 `problems` 数组的拼接文本（前端直接展示）。

### 5.4 服务读取

`GET /api/services/{name}` 增加两个字段：

- `stages`：配置里的显式节点（没有则为 `null`）；
- `effective_stages`：实际生效序列（含默认生成），并带 `generated: true` 标记，用于界面上那条「默认流水线」横幅。

## 6. 前端改造

### 6.1 弹窗结构

`#service-modal` 由「标题 + 一个 textarea」扩成：

```
service-modal
├─ header      标题 / 步骤条（基本信息 · 发布流水线）/ 关闭
├─ body
│   ├─ section#svc-basic   （第 1 步：名称、形态三选一、分组、端口、权重、归档）
│   └─ section#svc-pipeline（第 2 步：.pipeline-editor 三栏：节点库 / 序列 / 生成配置）
├─ footer      上一步（第 2 步可见）/ 高级 YAML 模式 / 保存并生效（校验不过则 disabled）
└─ #service-error
```

弹窗宽度：`min(920px, 96vw)`；`.pipeline-editor` 栅格 `190px minmax(0,1fr) 320px`，≤900px 收成单列（节点库变横向 chips，生成配置进 `<details>`）。

### 6.2 前端模块

`web/app.js` 新增一节 `// ---------- 发布流水线编辑 ----------`：

- `pipelineCatalog`：启动时 `GET /api/pipeline/catalog` 缓存，失败则用内置的只读副本兜底（保证断网也能编辑已有节点）；
- `pipeState = {name, type, stages, openIdx, touched, yamlMode}`；
- `insertNode(type)`：与原型同规则算插入位置；
- `validatePipe()`：本地先校验一遍（顺序 + 必填 + 范围），保证按钮即时可用；保存前再调 `/api/pipeline/preview` 拿服务端结论，服务端与前端结论不一致时以服务端为准并提示；
- `renderPipe()`：节点库 / 序列 / YAML / 校验面板四块；
- `pipelineYaml()`：仅用于右侧预览；真实落盘走后端 `yaml.safe_dump`，两边字段顺序与引号风格以服务端为准（AC-12 的稳定性由服务端保证）。

### 6.3 服务列表与详情

- 列表「配置」按钮文案不变，行为改成打开向导；
- 新增行内小字 `6 步`（取 `effective_stages.length`），点击打开只读节点清单；
- 详情抽屉 `openDetail()` 增加「发布流水线」小节：节点名 + 关键参数，只读，右上角「编辑流水线」。

### 6.4 样式

`web/console.css` 新增 `.pipeline-editor / .node-lib / .node-card / .node-params / .pipe-yaml / .pipe-checks` 一组；复用现有 `.field`、`.btn`、`--line`、`--blue` 等 token，不引入新字体与第三方库。

## 7. 测试计划

新增 `tests/test_pipeline_stages.py`（单测，不依赖网络）：

| 用例 | 覆盖 |
| --- | --- |
| `test_catalog_defaults_cover_all_types` | 三种形态都有默认链，节点都在目录内 |
| `test_default_stages_from_legacy_service` | 老配置（无 stages）生成等价链，参数取旧字段 |
| `test_validate_rejects_missing_checkout` / `..._two_deploys` / `..._deploy_type_mismatch` | AC-04 / AC-11 |
| `test_validate_rejects_unknown_type_and_param` | 目录封闭性 |
| `test_validate_param_required_and_range` | AC-05 / AC-06 |
| `test_duplicate_nonrepeatable` | AC-03 |
| `test_sync_legacy_fields_roundtrip` | AC-01 / AC-12 |
| `test_runner_dispatch_order` | 用桩替换 `_stage/_preflight/_deploy_stage/_health_stage`，断言调用顺序 |
| `test_preview_endpoint` | FastAPI TestClient |

回归：`python -m unittest discover -s tests -p "test_*.py"`，257 + 新增全绿。

手工验收：按产品设计 AC-01…AC-14 逐条走查，用 14 列用例台账记录。

## 8. 发布与回滚

- 版本：`__version__` 0.5.0 → 0.6.0（`app/__init__.py`、README 徽章、CHANGELOG 三处一致），静态资源 `?v=0.6.0`。
- 发布顺序：先合 main → 双推 → `hub-update`（deploy-hub 自身也是被管服务，走同一路径）；
- 回滚：`stages` 是纯新增字段，旧版本代码读到会忽略，回滚到 0.5.0 不影响老服务；但**新配置保存后回滚到 0.5.0 时节点编排界面不可见**，此时按默认链执行——需要在 CHANGELOG 里写明。
- 风险点：`runner` 改造是本期唯一动执行链的地方，先跑通「默认链等价性」（同一条服务改造前后日志阶段顺序与内容一致）再上线上服务。

## 9. 待拍板

| 编号 | 事项 | 建议 |
| --- | --- | --- |
| Q1 | `notify.result` 结果通知是否本期做成节点 | 不做，保持全局通知，节点库里以「即将支持」占位 |
| Q2 | 是否支持条件节点 `when`（如只有 main 分支才发布） | 不做，P1 再议 |
| Q3 | 老服务首次保存时是否强制把默认链写成显式 `stages` | 建议强制（写一次之后行为不再依赖代码里的默认链） |
| Q4 | 详情抽屉的只读节点清单是否本期就做 | 建议做，量很小且能让 operator 直接理解流程 |
