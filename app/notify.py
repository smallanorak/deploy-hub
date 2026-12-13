"""发布结果通知：多渠道路由（飞书/钉钉/企微/Slack/通用 webhook）。

配置示例：
    server:
      notify_on: failure          # failure | all | off，旧字段，作为默认策略
      public_base_url: https://example.com/hub
      notify_webhook: https://...  # 旧版单地址，等价于一条 generic 渠道
      notify_channels:
        - type: feishu
          url: https://open.feishu.cn/open-apis/bot/v2/hook/xxx
          secret: xxx
          on: failure
        - type: wecom
          url: https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=xxx
          on: all

原则：任何一条渠道失败都只写日志，不影响其它渠道，更不影响发布结果。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import time
import urllib.parse
from typing import Any, Callable, Optional

import httpx

from .settings import settings

TYPES = ("feishu", "dingtalk", "wecom", "slack", "generic")
_TIMEOUT = 5.0


def _server() -> dict[str, Any]:
    return (settings.raw.get("server") or {})


def notify_mode() -> str:
    # 每次现读，改配置后 /api/reload 即可生效，不用重启进程
    return str(_server().get("notify_on") or "failure").strip().lower()


def public_base_url() -> str:
    return str(_server().get("public_base_url") or "").rstrip("/")


def channels() -> list[dict[str, Any]]:
    """合并新旧两种配置：旧 notify_webhook 视为一条 generic 渠道。"""
    out: list[dict[str, Any]] = []
    raw = _server().get("notify_channels") or []
    if isinstance(raw, dict):
        raw = [raw]
    for item in raw:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        if not url:
            continue
        kind = str(item.get("type") or "generic").strip().lower()
        # 注意：YAML 1.1 会把 `on:` 解析成布尔键 True，所以两个键都要认；
        # 文档里推荐写 when:，更不容易踩坑。
        mode = item.get("on") or item.get(True) or item.get("when") or notify_mode()
        out.append({
            "type": kind if kind in TYPES else "generic",
            "url": url,
            "secret": str(item.get("secret") or "").strip(),
            "on": str(mode).strip().lower() or "failure",
        })
    legacy = str(_server().get("notify_webhook") or "").strip()
    if legacy and not any(c["url"] == legacy for c in out):
        out.append({"type": "generic", "url": legacy, "secret": "", "on": notify_mode()})
    return out


def _wants(on: str, status: str) -> bool:
    mode = (on or "failure").lower()
    if mode == "off":
        return False
    if mode == "all":
        return True
    return status != "success"


def should_send(status: str) -> bool:
    if notify_mode() == "off":
        return False
    return any(_wants(c["on"], status) for c in channels())


# ---------------- 消息体 ----------------

def _title(payload: dict[str, Any]) -> str:
    if payload.get("test"):
        return "🔔 通知渠道自检"
    status = payload.get("status") or ""
    icon = {"success": "✅", "failed": "❌", "cancelled": "⚪️"}.get(status, "ℹ️")
    return f"{icon} {payload.get('service') or '?'} 发布{ {'success': '成功', 'failed': '失败', 'cancelled': '已取消'}.get(status, status) }"


def _lines(payload: dict[str, Any]) -> list[str]:
    rows = [
        f"服务：{payload.get('service') or '-'}",
        f"结果：{payload.get('status') or '-'}",
        f"分支：{payload.get('branch') or '-'}",
        f"提交：{(payload.get('commit') or '-')[:8]}",
        f"耗时：{_fmt_ms(payload.get('duration_ms'))}",
    ]
    if payload.get("mode") and payload["mode"] != "deploy":
        rows.append(f"模式：{payload['mode']}")
    if payload.get("actor"):
        rows.append(f"操作人：{payload['actor']}")
    if payload.get("error"):
        rows.append(f"错误：{str(payload['error'])[:300]}")
    if payload.get("note"):
        rows.append(f"说明：{payload['note']}")
    base = public_base_url()
    if base:
        rows.append(f"详情：{base}/?deploy={payload.get('deploy_id') or ''}")
    return rows


def _fmt_ms(ms: Any) -> str:
    try:
        total = int(ms or 0)
    except (TypeError, ValueError):
        return "-"
    if total < 1000:
        return f"{total}ms"
    return f"{total / 1000:.1f}s"


def _text(payload: dict[str, Any]) -> str:
    return "\n".join([_title(payload)] + _lines(payload))


def build_body(channel: dict[str, Any], payload: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """按渠道返回 (最终 url, json body)。签名类渠道在这里拼时间戳与 sign。"""
    kind = channel["type"]
    url = channel["url"]
    text = _text(payload)
    title = _title(payload)

    if kind == "feishu":
        body: dict[str, Any] = {"msg_type": "text", "content": {"text": text}}
        if channel.get("secret"):
            ts = str(int(time.time()))
            key = f"{ts}\n{channel['secret']}".encode()
            sign = base64.b64encode(hmac.new(key, b"", hashlib.sha256).digest()).decode()
            body = {"timestamp": ts, "sign": sign, **body}
        return url, body

    if kind == "dingtalk":
        body = {"msgtype": "text", "text": {"content": f"{title}\n" + "\n".join(_lines(payload))}}
        if channel.get("secret"):
            # 钉钉：key=secret，待签名串=timestamp+"\n"+secret（与飞书的 key/待签名串正好相反）。
            # 这里写错会得到 HTTP 200 + errcode 310000，只有自检解析响应体才能发现。
            ts = str(int(time.time() * 1000))
            secret = channel["secret"]
            digest = hmac.new(secret.encode(), f"{ts}\n{secret}".encode(),
                              hashlib.sha256).digest()
            sign = urllib.parse.quote_plus(base64.b64encode(digest).decode())
            sep = "&" if "?" in url else "?"
            url = f"{url}{sep}timestamp={ts}&sign={sign}"
        return url, body

    if kind == "wecom":
        return url, {"msgtype": "markdown", "markdown": {"content": "\n".join(
            [f"**{title}**"] + [f"> {row}" for row in _lines(payload)])}}

    if kind == "slack":
        return url, {"text": f"*{title}*\n" + "\n".join(f"• {row}" for row in _lines(payload))}

    return url, {"source": "deploy-hub", "text": text, **payload}


# ---------------- 发送 ----------------

def _post(channel: dict[str, Any], payload: dict[str, Any],
          log: Optional[Callable[[str], None]]) -> bool:
    url, body = build_body(channel, payload)
    label = channel["type"]
    for attempt in (1, 2):  # 5xx/网络抖动重试一次；4xx 是地址或权限写错，重试没意义
        try:
            resp = httpx.post(url, json=body, timeout=_TIMEOUT)
            ok = 200 <= resp.status_code < 300
            if ok:
                if log:
                    log(f"[notify] {label} 推送成功")
                return True
            detail = (resp.text or "")[:200]
            if log:
                log(f"[notify] {label} 推送失败 HTTP {resp.status_code} {detail}")
            if resp.status_code < 500 and resp.status_code not in (408, 429):
                return False
        except Exception as exc:
            if log:
                log(f"[notify] {label} 推送异常（第 {attempt} 次）: {exc}")
        if attempt == 1:
            time.sleep(1)
    return False


def send(payload: dict[str, Any], log: Optional[Callable[[str], None]] = None) -> bool:
    """兼容旧调用：发给第一条渠道。"""
    chans = channels()
    if not chans:
        return False
    return _post(chans[0], payload, log)


def send_all(payload: dict[str, Any], log: Optional[Callable[[str], None]] = None) -> int:
    """逐渠道推送，返回成功条数；单条失败不影响其它渠道。"""
    status = str(payload.get("status") or "")
    targets = [c for c in channels() if _wants(c["on"], status)]
    if not targets:
        return 0
    ok_count = 0
    for channel in targets:
        if _post(channel, payload, log):
            ok_count += 1
    return ok_count


# ---------------- 自检 ----------------

def _mask(url: str) -> str:
    """地址里常带 hook token / key，回显时只留头尾，避免整串凭据出现在页面和日志里。"""
    if len(url) <= 48:
        return url
    head, tail = url[:36], url[-6:]
    return f"{head}…{tail}"


def list_channels() -> list[dict[str, Any]]:
    return [{"type": c["type"], "url": _mask(c["url"]), "on": c["on"],
             "signed": bool(c.get("secret"))} for c in channels()]


def probe(only: Optional[list[str]] = None,
          payload: Optional[dict[str, Any]] = None) -> list[dict[str, Any]]:
    """给每条渠道发一条测试消息，逐渠道返回结果；不重试、不抛异常。

    平台类机器人（飞书/钉钉/企微）出错时 HTTP 仍是 200，要看响应体里的 code，所以这里解析 JSON。
    """
    sample = payload or {
        "service": "deploy-hub", "status": "success", "branch": "main",
        "commit": "0000000", "duration_ms": 0, "mode": "deploy",
        "actor": "notify-test", "deploy_id": "", "test": True,
        "note": "这是一条测试通知，收到即代表该渠道配置正确",
    }
    out: list[dict[str, Any]] = []
    for channel in channels():
        if only and channel["type"] not in only:
            continue
        url, body = build_body(channel, sample)
        started = time.time()
        item: dict[str, Any] = {"type": channel["type"], "url": _mask(channel["url"]),
                                "ok": False, "status": None, "ms": 0, "detail": ""}
        try:
            resp = httpx.post(url, json=body, timeout=_TIMEOUT)
            item["status"] = resp.status_code
            item["ok"] = 200 <= resp.status_code < 300
            if not item["ok"]:
                item["detail"] = (resp.text or "")[:200]
            else:
                try:
                    data = resp.json()
                    code = data.get("code", data.get("errcode", data.get("status_code")))
                    if code not in (None, 0):
                        item["ok"] = False
                        item["detail"] = str(data)[:200]
                except Exception:
                    pass
        except Exception as exc:
            item["detail"] = f"{type(exc).__name__}: {exc}"[:200]
        item["ms"] = int((time.time() - started) * 1000)
        out.append(item)
    return out