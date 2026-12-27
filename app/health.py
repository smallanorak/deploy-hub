"""服务健康总览：只读探测各服务当前存活状态，不参与发布成败判定。

探测口径与发布时的 healthcheck 阶段一致；结果按 TTL 缓存，实时态不落库。
"""
from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Optional

import httpx

from . import db

HEALTH_TTL_SEC = 30
_HTTP_TIMEOUT = 5.0

_cache: dict[str, dict[str, Any]] = {}
_cache_lock = __import__("threading").Lock()


def _has_systemd() -> bool:
    return (not sys.platform.startswith("win")) and Path("/run/systemd/system").exists()


def _systemd_active(service_name: str) -> Optional[bool]:
    """返回单元是否 active；无 systemd 或未配置单元名时返回 None（不参与判定）。"""
    if not service_name or not _has_systemd():
        return None
    try:
        rc = subprocess.run(
            ["systemctl", "is-active", service_name],
            capture_output=True, text=True, timeout=5,
        ).returncode
        return rc == 0
    except (OSError, subprocess.TimeoutExpired):
        return None


def _expect_list(hc: dict[str, Any]) -> list[int]:
    expect = hc.get("expect_status", 200)
    if isinstance(expect, int):
        return [expect]
    return list(expect or [200])


def _probe_http(url: str, expect: list[int]) -> tuple[bool, Optional[int], str, str]:
    """返回 (是否通过, 状态码, 原因, 归类：conn=连接问题 / unknown=无法归类)。"""
    try:
        resp = httpx.get(url, timeout=_HTTP_TIMEOUT, follow_redirects=True)
        if resp.status_code in expect:
            return True, resp.status_code, f"HTTP {resp.status_code}", "ok"
        return False, resp.status_code, f"HTTP {resp.status_code}", "conn"
    except httpx.ConnectError:
        return False, None, "连接失败", "conn"
    except httpx.ConnectTimeout:
        return False, None, "连接超时", "conn"
    except Exception as exc:  # 非连接类异常无法归类，交给上层判 unknown
        return False, None, f"探测异常：{type(exc).__name__}", "unknown"


def probe(service: dict[str, Any]) -> dict[str, Any]:
    """对单个服务做一次健康探测，返回归类后的健康结果。"""
    if service.get("archived"):
        return {"state": "archived", "detail": "归档·不发布",
                "checked_at": db.now_iso(), "http_status": None}

    hc = service.get("healthcheck") or {}
    url = hc.get("url")
    if not url:
        return {"state": "unknown", "detail": "未配置健康检查",
                "checked_at": db.now_iso(), "http_status": None}

    expect = _expect_list(hc)
    http_ok, http_status, detail, category = _probe_http(url, expect)

    jar_cfg = service.get("jar") or {}
    unit_name = jar_cfg.get("service_name")
    unit_active = _systemd_active(unit_name) if unit_name else None

    if unit_active is False:
        state = "degraded"
        detail = f"单元 {unit_name} 非 active"
    elif category == "unknown":
        state = "unknown"
    elif http_ok:
        state = "healthy"
    else:
        state = "degraded"

    return {"state": state, "detail": detail,
            "checked_at": db.now_iso(), "http_status": http_status}


def _cache_key(service: dict[str, Any]) -> str:
    hc = service.get("healthcheck") or {}
    expect = str(hc.get("expect_status", 200))
    return f"{service.get('name')}|{hc.get('url')}|{expect}"


def probe_cached(service: dict[str, Any]) -> dict[str, Any]:
    """带 TTL 缓存的探测；缓存内直接复用，不重复打服务。"""
    key = _cache_key(service)
    now = time.time()
    with _cache_lock:
        hit = _cache.get(key)
        if hit and now - hit["_ts"] < HEALTH_TTL_SEC:
            return {k: v for k, v in hit.items() if not k.startswith("_")}

    result = probe(service)
    with _cache_lock:
        _cache[key] = {**result, "_ts": now}
    return result


def clear_cache() -> None:
    """测试与配置 reload 后清空缓存，避免读到旧结果。"""
    with _cache_lock:
        _cache.clear()
