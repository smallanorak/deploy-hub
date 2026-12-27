# N1 服务健康总览 · 详细设计

> 对应 backlog：N1　日期：2026-12-27　状态：已实现，待上线。
> 范围：只读探测各服务当前存活状态并在卡片呈现；不改动发布流水线的成败判定，不做健康历史落库与趋势（列入 P2）。

## 1. 目标与背景

平台卡片目前只反映"最近一次发布结果"，进程挂掉、端口不监听这类当前存活问题要逐个点进去才发现。本次在卡片上给出每个服务的实时健康状态，把"最近发布成功"和"现在是否在线"两件事分开呈现。

线上 12 个条目：5 个 jar（systemd 托管）+ 7 个静态（nginx 托管）。所有条目均已配置 `healthcheck.url`；jar 条目配置 `jar.service_name`，静态条目无独立系统单元。

## 2. 状态口径

| 状态 | 含义 | 判定规则 |
|---|---|---|
| `healthy` | 在线正常 | 配置了探测 url；HTTP 探测命中 `expect_status`；jar 条目若配了 `service_name`，对应 systemd 单元为 active |
| `degraded` | 在线异常 | 探测 url 已配，但连接失败 / 超时 / 状态码不在 `expect_status`；或 jar 对应单元不 active |
| `unknown` | 无法判定 | 未配置 `healthcheck.url`；或探测过程抛异常无法归类（区别于明确连不上） |

补充规则：
- 正在排队 / 发布中的任务不参与健康判定，以发布完成后的探测为准；进行中卡片仍沿用现有"发布中"标识。
- 静态条目无系统单元，只按 HTTP 结果判定。
- docker 形态本期生产未使用，探测口径预留，不在本期实现。

## 3. 探测设计

### 3.1 可复用能力

- HTTP 探测口径沿用 `deployers.wait_health`：`httpx.get(url, timeout=5, follow_redirects=True)`，状态码命中 `expect_status` 即通过。
- 单元探测：jar 条目执行 `systemctl is-active <service_name>`，退出码 0 记 active；未配 `service_name` 跳过单元判定。
- 并发与降级口径沿用 `/api/summary`：线程池并发探测，单个服务失败按 `unknown` 降级，绝不让一个服务连不上拖垮整页。

### 3.2 探测结果结构

每服务返回：

```json
{
  "state": "healthy | degraded | unknown",
  "detail": "HTTP 200",
  "checked_at": "2026-12-27T13:55:00+00:00",
  "http_status": 200
}
```

- `detail`：可读原因（状态码 / 超时 / 连接拒绝 / 单元非 active / 未配置 url）。
- `http_status`：命中时回填状态码，未命中或异常为 `null`。

### 3.3 缓存

- 实时态不入库。按 `服务名 + url + expect_status` 为 key 缓存，TTL 30 秒（常量 `HEALTH_TTL_SEC`）。
- 缓存命中直接返回上次结果，30 秒内重复打开页面不重复打各服务。
- 探测异常写入 `unknown` 并参与短 TTL 缓存，避免抖动期反复探测。

## 4. 接口设计

并入现有 `GET /api/services`，每个服务对象增加 `health` 字段，不新增独立接口（避免前端两次请求）。鉴权沿用 `VIEWER`。

```
GET /api/services
→ 服务对象新增：
  "health": { "state", "detail", "checked_at", "http_status" }
```

- 列表组装时并发探测（线程池，并发度 3），探测结果带缓存。
- 后端 `/api/summary` 本期不新增健康字段；概览条的异常计数由前端在已加载的服务列表上统计 `degraded` 数量，不额外请求后端。

## 5. 前端设计

- 卡片标题旁 badges 最前加健康状态点：`health--healthy / degraded / unknown`；颜色绿 / 黄 / 灰（红仅用于明确异常，与现有失败红区分）。
- 悬停提示：探测时间 + `detail` + HTTP 状态；未配置探测的条目显示灰点，不误报红。
- 概览条新增"仅看异常"按钮，显示当前 `degraded` 数量；点击后列表只保留 `degraded` 服务，`unknown` 不计入异常计数；与现有分组、关键字筛选叠加生效。

## 6. 落点文件

| 文件 | 改动 |
|---|---|
| `app/health.py`（新增） | HTTP 探测纯函数、systemd 单元判定、聚合状态归类、结果缓存 |
| `app/main.py` | `/api/services` 列表并发探测并并入 `health` 字段 |
| `web/app.js` | 卡片渲染健康点；"仅看异常"筛选 chip |
| `web/style.css` | 健康点颜色与尺寸样式 |
| `tests/test_health.py`（新增） | 探测命中 / 未命中 / 超时 / 异常；单元 active 判定；聚合状态归类；缓存 TTL |

## 7. 验收要点

1. 未配 url → `unknown` 灰点；配 url 且探测通过 → `healthy`；连接失败 / 超时 → `degraded`；jar 单元非 active → `degraded`。
2. 单个服务探测异常不影响其它服务，列表正常返回。
3. 30 秒内重复请求命中缓存，不重复发起探测。
4. 健康探测为只读，不影响现有发布、回滚、队列与审计流程。
5. 概览异常计数只统计 `degraded`；"仅看异常"筛选只保留 `degraded`，与分组、关键字筛选叠加生效。
6. 单测全绿；接入线上后 12 个条目状态点与实际存活一致。

## 8. 边界与不做

- 不做健康历史落库、耗时 / 可用性趋势线（P2 N12）。
- 不做健康异常通知 / 告警渠道（另列需求）。
- 不替发布流程做拦截：健康探测只读，流水线成败仍由发布时的 healthcheck 阶段判定。
- 不实现 docker 形态探测（生产未用，预留口径）。
