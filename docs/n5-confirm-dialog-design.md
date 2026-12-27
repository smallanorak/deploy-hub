# N5 二次确认弹窗统一 · 详细设计

> 对应 backlog：N5　日期：2026-12-27　版本：v0.3.5。

## 1. 目标与背景

平台内取消发布、版本回滚、删除服务三处危险动作仍使用浏览器原生 `confirm()`，弹窗样式由系统决定，与页面自定义 modal 风格不一致，移动端观感割裂。本需求把这三处二次确认统一替换为页面内自定义弹窗，复用既有 modal 样式与危险按钮口径。

本次只改前端交互层，后端接口、发布/回滚/取消的业务动作与鉴权口径均不变。

## 2. 现状

`web/app.js` 内三处原生确认：

| 触发动作 | 位置 | 原生文案要点 |
|---|---|---|
| 取消发布 | `cancelActive()` | 「确定取消当前发布 `<deployId>` 吗？」 |
| 版本回滚 | `rollbackTo(name, deployId)` | 回滚到指定版本，直接还原产物并重启，当前版本另存一份 |
| 删除服务配置 | `deleteService()` | 只删平台配置，不卸载服务、不删已发布版本 |

既有可复用资产：`.modal-mask` / `.modal` / `.modal-actions` 布局、`.btn-ghost`、`.btn-danger`、`.btn-primary`；遮罩点击自身关闭、Esc 关闭的既有交互范式。

## 3. 方案

### 3.1 通用确认弹窗

在 `web/index.html` 新增一个独立弹窗 `#confirm-modal`：标题 `#confirm-title`、正文 `#confirm-message`、取消按钮 `#confirm-cancel`、确认按钮 `#confirm-ok`。

在 `web/app.js` 实现 Promise 化的 `confirmDialog(opts)`：

- 入参：`title`、`message`、`okText`、`danger`（缺省 `true`）。
- 返回 `Promise<boolean>`：确认按钮 resolve `true`；取消按钮、遮罩点击、Esc resolve `false`。
- 确认按钮按 `danger` 切换 `btn-danger` / `btn-primary`；危险操作默认红色口径。
- 弹窗打开时把焦点放到确认按钮；未关闭前再次打开以旧 Promise 先 resolve `false`，避免悬挂回调。

### 3.2 三处接入

三个触发函数改为 `await confirmDialog(...)`，返回 `false` 即直接返回，不进入原有请求分支：

- `cancelActive()`：标题「取消发布」，文案含当前 `deployId`，确认文案「取消发布」，危险口径。
- `rollbackTo()`：标题「版本回滚」，文案含服务名与目标版本，确认文案「回滚」，危险口径。
- `deleteService()`：标题「删除服务配置」，文案含服务名，确认文案「删除」，危险口径。

## 4. 落点文件

| 文件 | 改动 |
|---|---|
| `web/index.html` | 新增 `#confirm-modal` 结构（标题/正文/取消/确认） |
| `web/app.js` | 注册弹窗元素；实现 `confirmDialog` 与关闭逻辑；接入按钮、遮罩、Esc 事件；三处原生 `confirm` 改为 await 确认弹窗 |
| `web/style.css` | 不新增样式，复用既有 modal 与按钮类 |

## 5. 交互规则

- 确认：点击确认按钮，关闭弹窗并继续原动作。
- 取消：点击取消按钮、点击遮罩空白处、按 Esc，关闭弹窗且不执行原动作。
- 弹窗不收集额外输入（不像发布原因弹窗那样填文本），只做是/否确认。
- Esc 关闭优先级与既有其它 modal 保持一致：同一时刻只显示一个确认弹窗。

## 6. 验收要点

1. 取消发布、回滚、删除三处均由自定义弹窗确认，不再出现原生 `confirm()`。
2. 弹窗标题、正文、确认文案与对应动作一致，危险操作确认为红色按钮。
3. 确认后才发起对应请求；取消/遮罩/Esc 不发起请求。
4. 页面内不再残留原生 `confirm(` / `window.confirm(` / `alert(` 调用。
5. 既有发布原因弹窗、版本列表弹窗、抽屉等开关与交互不受影响。

## 7. 边界与不做

- 不改后端接口、不改动作的鉴权与失败处理。
- 不做确认弹窗的输入校验、表单或二次输入（如删除确认名）。
- 不调整既有 modal 的通用布局与按钮配色。
