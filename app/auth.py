"""访问控制：多用户令牌 + 角色。

规则：
- 配置了 `server.users` 就按用户令牌反查身份与角色（admin / operator / viewer）。
- 没配 users 但设了 DEPLOY_HUB_TOKEN：token 即 admin，行为与旧版一致。
- 两者都没配：匿名 admin（本地开发/内网自用）。

角色边界：
- viewer 只读；
- operator 能发布、取消、回滚；
- admin 还能改服务配置、重载配置、删除服务。
"""
from __future__ import annotations

import hmac
import os
import threading
import time
from dataclasses import dataclass

from fastapi import HTTPException, Request

from . import users as user_store
from .settings import settings

ROLE_ORDER = {"viewer": 1, "operator": 2, "admin": 3}
_ROLES_ALL = ("viewer", "operator", "admin")

# 令牌爆破和审计表膨胀的兜底：同 IP 5 分钟内「带错令牌」30 次，锁 5 分钟。
# 只统计带了 Bearer 且校验不通过的请求：浏览器没填令牌时的正常轮询、探活、健康检查
# 都不算爆破，否则打开页面刷新几轮就能把自己锁在门外。
FAIL_WINDOW = 300.0
FAIL_LIMIT = 30
BLOCK_SECONDS = 300.0
_fail_lock = threading.Lock()
_fails: dict[str, list[float]] = {}


def _throttled(ip: str) -> bool:
    now = time.monotonic()
    with _fail_lock:
        stamps = [t for t in _fails.get(ip, []) if now - t < FAIL_WINDOW]
        if stamps:
            _fails[ip] = stamps
        else:
            _fails.pop(ip, None)
        return len(stamps) >= FAIL_LIMIT and now - stamps[-1] < BLOCK_SECONDS


def _record_failure(ip: str) -> None:
    now = time.monotonic()
    with _fail_lock:
        _fails.setdefault(ip, []).append(now)
        if len(_fails) > 1024:  # 防止被大量伪造来源撑爆内存
            for key in [k for k, v in _fails.items() if not v or now - v[-1] > FAIL_WINDOW]:
                _fails.pop(key, None)


def reset_throttle() -> None:
    with _fail_lock:
        _fails.clear()


@dataclass(frozen=True)
class User:
    name: str
    role: str
    source: str = "token"  # token（env/配置令牌） / session（账号密码登录） / anonymous
    must_change_password: bool = False


def _server() -> dict:
    return (settings.raw.get("server") or {})


def users() -> list[dict]:
    """读 `server.users`，支持列表或 {name: {token, role}} 两种写法。每次现读，改配置即生效。"""
    raw = _server().get("users") or []
    if isinstance(raw, dict):
        raw = [{"name": k, **(v or {})} for k, v in raw.items()]
    out: list[dict] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        token = str(item.get("token") or "").strip()
        role = str(item.get("role") or "admin").strip().lower()
        if not name or not token:
            continue
        out.append({"name": name, "token": token,
                    "role": role if role in ROLE_ORDER else "admin"})
    return out


def allow_anon() -> bool:
    """显式放开匿名 admin 的开关：仅本地开发/内网自用场景主动设置 DEPLOY_HUB_ALLOW_ANON=1。"""
    return os.environ.get("DEPLOY_HUB_ALLOW_ANON", "").strip().lower() in ("1", "true", "yes")


def auth_required() -> bool:
    # 默认 fail-closed：未配置任何凭据时也要求鉴权（/api 均 401），避免漏配凭据直接裸奔成匿名 admin；
    # 只有显式设置 DEPLOY_HUB_ALLOW_ANON=1 才放行为匿名 admin。
    has_credential = bool(settings.token) or bool(users()) or user_store.login_enabled()
    return has_credential or not allow_anon()


def _match(token: str) -> User | None:
    if not token:
        return None
    for item in users():
        if hmac.compare_digest(token, item["token"]):
            return User(item["name"], item["role"])
    # 兼容：DEPLOY_HUB_TOKEN 始终是 admin，避免多用户配置写坏后彻底进不去
    if settings.token and hmac.compare_digest(token, settings.token):
        return User("admin", "admin")
    return None


_UNAUTHORIZED = "无效或缺失的访问令牌"


def resolve(request: Request) -> User:
    if not auth_required():
        return User("anonymous", "admin")
    ip = client_ip(request)
    header = request.headers.get("authorization", "")
    token = header[7:].strip() if header.lower().startswith("bearer ") else ""

    # 先校验令牌：带上正确令牌一律放行，不受限流影响。
    # 否则一旦被其他错误尝试锁住，正确令牌也会被 429 挡在门外，人再想恢复只能干等。
    user = _match(token) if token else None
    if not user and token:
        # 账号密码登录换来的会话令牌：同一位置解析，前端与脚本共用一条 Bearer 管线
        sess = user_store.resolve_session(token)
        if sess:
            user = User(sess["name"], sess["role"], "session", sess["must_change_password"])
    if user:
        with _fail_lock:
            _fails.pop(ip, None)
        return user

    # 没带令牌是「还没登录」，不是爆破，只回 401、不计失败：
    # 前端在令牌框为空时会持续轮询服务列表和发布历史，计数会让页面自己把访客锁死。
    if not token:
        raise HTTPException(401, _UNAUTHORIZED)

    # 带了令牌但不匹配才算爆破特征：已锁就直接 429（锁定期间不再累计，避免锁被无限续期）。
    if _throttled(ip):
        raise HTTPException(429, "令牌错误次数过多，请稍后再试",
                            headers={"Retry-After": str(int(BLOCK_SECONDS))})
    _record_failure(ip)
    raise HTTPException(401, _UNAUTHORIZED)


def require(*roles: str):
    """依赖工厂，按角色高低判定：require("viewer") 全部登录用户可用，
    require("operator") 为 operator 及以上，require("admin") 仅 admin。"""
    allowed = tuple(r for r in roles if r in ROLE_ORDER) or ("viewer",)
    need = min(ROLE_ORDER[r] for r in allowed)

    def dep(request: Request) -> User:
        user = resolve(request)
        if ROLE_ORDER.get(user.role, 0) < need:
            raise HTTPException(
                403, f"当前用户 {user.name}（{user.role}）无权执行该操作，需要 {'/'.join(allowed)} 及以上")
        return user

    return dep


_LOOPBACK = {"127.0.0.1", "::1", "localhost"}


def client_ip(request: Request) -> str:
    """取真实来源 IP。

    只有直连方是 nginx（本机回环）时才采信 X-Forwarded-For 的最后一跳：
    否则任何人直接打 9900 端口、自带一个 XFF 头，就能冒充白名单里的 IP 绕过
    webhook 的 allow_ips。多级反代时由 nginx 用 $proxy_add_x_forwarded_for 追加真实来源。
    """
    peer = getattr(request.client, "host", "") or ""
    fwd = request.headers.get("x-forwarded-for", "")
    if fwd and peer in _LOOPBACK:
        parts = [p.strip() for p in fwd.split(",") if p.strip()]
        if parts:
            return parts[-1]
    return peer


def role_of(name: str) -> str:
    for item in users():
        if item["name"] == name:
            return item["role"]
    return "admin"


def can(user: User, *roles: str) -> bool:
    allowed = tuple(r for r in roles if r in ROLE_ORDER) or ("viewer",)
    return ROLE_ORDER.get(user.role, 0) >= min(ROLE_ORDER[r] for r in allowed)