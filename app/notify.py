"""发布结果通知：把一次发布的最终状态推到可配置的 webhook。

默认关闭（server.notify_webhook 为空即不发），配置后可选只发失败或全量。
推送本身失败只写日志，绝不影响发布结果。
"""
from __future__ import annotations

from typing import Any, Callable, Optional

import httpx

from .settings import settings


def _server() -> dict[str, Any]:
    return (settings.raw.get("server") or {})


def webhook_url() -> str:
    # 每次现读，改配置后 /api/reload 即可生效，不用重启进程
    return str(_server().get("notify_webhook") or "").strip()


def notify_mode() -> str:
    return str(_server().get("notify_on") or "failure").strip().lower()


def should_send(status: str) -> bool:
    mode = notify_mode()
    if not webhook_url() or mode == "off":
        return False
    if mode == "all":
        return True
    return status != "success"  # 默认只推失败/取消


def send(payload: dict[str, Any], log: Optional[Callable[[str], None]] = None) -> bool:
    """推一条通知，返回是否成功。异常一律吞掉，避免把发布流程带崩。"""
    url = webhook_url()
    if not url:
        return False
    body = {"source": "deploy-hub", **payload}
    try:
        resp = httpx.post(url, json=body, timeout=5)
        ok = 200 <= resp.status_code < 300
        if log:
            log(f"[notify] 推送{'成功' if ok else '失败'} HTTP {resp.status_code}")
        return ok
    except Exception as exc:
        if log:
            log(f"[notify] 推送异常，已忽略: {exc}")
        return False