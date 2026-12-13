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
from dataclasses import dataclass

from fastapi import HTTPException, Request

from .settings import settings

ROLE_ORDER = {"viewer": 1, "operator": 2, "admin": 3}
_ROLES_ALL = ("viewer", "operator", "admin")


@dataclass(frozen=True)
class User:
    name: str
    role: str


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


def auth_required() -> bool:
    return bool(settings.token) or bool(users())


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


def resolve(request: Request) -> User:
    if not auth_required():
        return User("anonymous", "admin")
    header = request.headers.get("authorization", "")
    token = header[7:].strip() if header.lower().startswith("bearer ") else ""
    user = _match(token)
    if not user:
        raise HTTPException(401, "无效或缺失的访问令牌")
    return user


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


def client_ip(request: Request) -> str:
    """取真实来源 IP：nginx 转发时看 X-Forwarded-For 的最后一跳，否则用直连地址。"""
    fwd = request.headers.get("x-forwarded-for", "")
    if fwd:
        parts = [p.strip() for p in fwd.split(",") if p.strip()]
        if parts:
            return parts[-1]
    return getattr(request.client, "host", "") or ""


def role_of(name: str) -> str:
    for item in users():
        if item["name"] == name:
            return item["role"]
    return "admin"


def can(user: User, *roles: str) -> bool:
    allowed = tuple(r for r in roles if r in ROLE_ORDER) or ("viewer",)
    return ROLE_ORDER.get(user.role, 0) >= min(ROLE_ORDER[r] for r in allowed)