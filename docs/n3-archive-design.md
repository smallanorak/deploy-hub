# N3 归档占位条目处理与产物口径复核 · 详细设计

> 对应 backlog：N3　日期：2026-12-27　状态：已上线（0.3.3），线上复核通过。
> 范围：为不再走平台部署的归档占位条目提供显式标记与排除口径，并补齐静态服务产物路径校验规则；不改发布流水线与历史记录。

## 1. 目标与背景

线上清单中 `tcm-clinic-miniprogram` 这类条目是原生小程序工程，上传仍走开发者工具/CI，平台不部署、不探活：`web_root` 为空、无 `healthcheck`、`port: 0`、`build.skip`。但它目前仍出现在卡片列表、被健康探测归类为 `unknown`、卡片上渲染健康点与发布入口，容易误导发布与排查。

同时复核静态条目产物目录口径，并把"非归档静态服务必须配产物路径"沉淀为配置校验规则，避免新增静态服务接错目录。

## 2. 现状摸底结论

线上 7 个 static 条目产物目录自洽情况：

| 条目 | source_dir | web_root | 结论 |
|---|---|---|---|
| xiushenji-h5 | `.` | /var/www/xiushenji-h5 | 自洽 |
| liteerp-web | lite-erp-web/dist | /var/www/liteerp-web | 自洽 |
| tcm-clinic-web | web/dist | /var/www/tcm-web | 自洽 |
| faq-console | faq-platform-server/src/main/resources/static/console | /var/www/faq-console | 自洽 |
| tcm-clinic-miniprogram | miniprogram | （空） | 归档占位，待标记 |
| reading-admin | dist | /var/www/reading-web | 自洽 |
| reading-app | docs/download-site | /var/www/reading-app | 自洽 |

- 现有 `enabled` 字段：后端 `deploy` / `rollback` / webhook 已对 `enabled=false` 返回 409；前端卡片按 `enabled === false` 灰显、不渲染批量勾选。
- 健康探测 `health.probe` 对未配 `healthcheck.url` 的条目归 `unknown`；概览异常计数只统计 `degraded`，`unknown` 不计入异常。
- 配置校验 `service_store.validate`：static 强制要求 `source_dir`，但未校验 `web_root`。

## 3. 配置字段

服务清单新增可选布尔字段 `archived`（默认 `false`）。

- `enabled: false`：临时停用，可随时恢复；`archived: true`：归档退役，不再走平台部署、探测与计数。
- 后端判定"不可操作"时，`enabled` 或 `archived` 任一为真即拒绝（与现有 409 口径一致）。
- 归档条目在配置上显式标注 `archived: true`，不靠"web_root 为空"这种隐式状态推断。

## 4. 后端设计

### 4.1 配置校验（`app/service_store.py`）

- `archived` 取值必须为布尔；缺省按 `false`。
- 非归档 `static`：必须配置非空 `static.source_dir` 与 `static.web_root`；归档条目放宽 `web_root`、`healthcheck`、`port` 校验，允许空 / 0。
- 其它类型（jar / docker）校验口径不变。

### 4.2 健康探测（`app/health.py`）

- `probe` 对 `archived=true` 直接返回 `state="archived"`、`detail="归档·不发布"`，不发起 HTTP 与 systemd 探测；`probe_cached` 同口径。
- `archived` 不进入 `healthy / degraded / unknown` 三档，概览异常计数天然排除。

### 4.3 清单与操作拦截（`app/main.py`）

- `/api/services` 响应每条服务返回 `archived` 字段。
- `deploy` / `rollback` 对 `enabled` 或 `archived` 为真的条目返回 409，消息区分"已禁用 / 已归档"；webhook 回调对归档/停用条目直接返回 `ignored` 并不入队（与既有停用口径一致），不走到签名校验与发布入队。
- 历史发布记录、版本记录不因归档删除；按服务名查询历史的链路不变。

## 5. 前端设计（`web/app.js`、`web/style.css`）

- 归档卡片灰显（复用现有 disabled 视觉），徽章区增加「归档·不发布」标记；不渲染健康点，不渲染发布按钮与批量勾选框。
- 保留版本 / 历史 / 配置查看入口；「只看异常」筛选与批量发布选择均排除归档条目。
- 关键字搜索可检索到归档条目（保留可查找性），但不改变其不可操作状态。

## 6. 落点文件

| 文件 | 改动 |
|---|---|
| `app/service_store.py` | `archived` 布尔校验；非归档 static 校验 `web_root`；归档条目放宽产物路径校验 |
| `app/health.py` | 归档条目直接返回 `archived` 态，不探测 |
| `app/main.py` | 清单返回 `archived`；发布 / 回滚 / webhook 拦截归档条目 |
| `web/app.js` | 归档卡片灰显、徽章、隐藏发布/勾选、筛选排除 |
| `web/style.css` | 归档徽章样式 |
| `config/services.yaml` | 模板注释说明 `archived` 口径 |
| `docs/CONFIG_REFERENCE.md` | 服务字段与校验规则说明 |

## 7. 验收要点

1. 归档条目在列表可见、标注「归档·不发布」，不参与健康探测与异常计数，不出现健康点。
2. 归档条目不可触发发布 / 回滚（409），webhook 回调被忽略不入队；历史版本与日志仍可查看。
3. 非归档静态服务缺 `web_root` 时配置校验报错；归档条目允许空产物路径。
4. 其余 jar / docker 条目与既有静态条目的校验、探测、发布行为不回归。
5. 单测覆盖：归档探测归类、归档拦截发布、非归档静态缺 web_root 报错、归档放行空 web_root。

## 8. 边界与不做

- 不删除历史发布记录、版本产物与代码仓库；不提供归档条目一键下线（保留在清单便于追溯）。
- 不做归档条目独立分组视图；不改变 `enabled` 既有语义。
- 不对归档条目做构建产物目录比对或健康检查。
