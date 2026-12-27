"""账号密码登录：用户表 + 会话表 + 密码哈希 + 种子账户。

与 env 令牌的关系：账号密码换回来的是**会话令牌**，和 `DEPLOY_HUB_TOKEN` 走同一条
Bearer 管线（见 `auth.resolve`）。前端只认一个 localStorage 值，脚本/CI/webhook
继续用 env 令牌，互不影响。

几条边界写死在这里，接口层不再重复判断：
- 角色只有 admin / operator；开发账户即 operator，能发布不能管人。
- 密码只存 PBKDF2-HMAC-SHA256 哈希，库里再看不到明文。
- 会话表只存令牌的 SHA-256，库泄露也拿不到可直接复用的令牌。
- 登录失败按来源 IP 限流，但正确密码始终能穿透锁定（与令牌限流同一套语义）。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import re
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone

from . import db

ROLES = ("admin", "operator")
DEFAULT_ROLE = "operator"
ROLE_LABELS = {"admin": "管理员", "operator": "开发账户", "viewer": "只读"}


def role_label(role: str | None) -> str:
    """角色中文名，给审计日志和界面用；未知角色原样返回。"""
    return ROLE_LABELS.get(str(role or ""), str(role or ""))

PBKDF2_ITER = 200_000
PASSWORD_MIN = 8
PASSWORD_MAX = 128
USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{3,32}$")

SESSION_HOURS = float(os.environ.get("DEPLOY_HUB_SESSION_HOURS", "12") or 12)
SESSION_MAX_DAYS = 30
TOUCH_SECONDS = 60.0  # 会话续期节流：一分钟内同一个会话只写一次库

# 登录爆破兜底：同 IP 5 分钟错 10 次锁 5 分钟（比 API 令牌的 30 次更严，口令更值钱）
LOGIN_WINDOW = 300.0
LOGIN_LIMIT = 10
LOGIN_BLOCK = 300.0

_lock = threading.Lock()
_login_lock = threading.Lock()
_login_fails: dict[str, list[float]] = {}


class UserError(Exception):
    """用户域的可预期错误：接口层直接转成对应状态码与中文提示。"""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


# ---------------- 时间与哈希 ----------------

def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def _parse(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITER)
    return "pbkdf2_sha256$%d$%s$%s" % (
        PBKDF2_ITER,
        base64.b64encode(salt).decode("ascii"),
        base64.b64encode(dk).decode("ascii"),
    )


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, iter_s, salt_b64, hash_b64 = (stored or "").split("$")
        if algo != "pbkdf2_sha256":
            return False
        salt = base64.b64decode(salt_b64)
        expect = base64.b64decode(hash_b64)
        dk = hashlib.pbkdf2_hmac("sha256", (password or "").encode("utf-8"), salt, int(iter_s))
    except Exception:
        return False
    return hmac.compare_digest(dk, expect)


def check_password_strength(password: str) -> None:
    if len(password or "") < PASSWORD_MIN:
        raise UserError(400, f"密码至少 {PASSWORD_MIN} 位")
    if len(password) > PASSWORD_MAX:
        raise UserError(400, f"密码不能超过 {PASSWORD_MAX} 位")
    if not re.search(r"[A-Za-z]", password) or not re.search(r"\d", password):
        raise UserError(400, "密码需同时包含字母和数字")


def _check_username(username: str) -> str:
    name = (username or "").strip()
    if not USERNAME_RE.match(name):
        raise UserError(400, "用户名需 3-32 位，仅限字母、数字、下划线")
    return name


def _check_role(role: str) -> str:
    r = (role or DEFAULT_ROLE).strip().lower()
    if r not in ROLES:
        raise UserError(400, "角色只能是 admin 或 operator")
    return r


def token_hash(token: str) -> str:
    return hashlib.sha256((token or "").encode("utf-8")).hexdigest()


# ---------------- 表 ----------------

def init_db() -> None:
    with _lock, db.conn() as c:
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS hub_user (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'operator',
                display_name TEXT NOT NULL DEFAULT '',
                enabled INTEGER NOT NULL DEFAULT 1,
                must_change_password INTEGER NOT NULL DEFAULT 0,
                created_at TEXT,
                updated_at TEXT,
                last_login_at TEXT
            );
            CREATE TABLE IF NOT EXISTS hub_session (
                token_hash TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                created_at TEXT,
                last_seen_at TEXT,
                expires_at TEXT,
                ip TEXT,
                user_agent TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_hub_session_user ON hub_session(user_id);
            """
        )
    cleanup_expired()


def cleanup_expired() -> int:
    now = _iso(_now())
    with _lock, db.conn() as c:
        cur = c.execute("DELETE FROM hub_session WHERE expires_at < ?", (now,))
        return cur.rowcount or 0


# ---------------- 用户 ----------------

def _public(row) -> dict:
    return {
        "id": row["id"],
        "username": row["username"],
        "role": row["role"],
        "display_name": row["display_name"] or "",
        "enabled": bool(row["enabled"]),
        "must_change_password": bool(row["must_change_password"]),
        "created_at": row["created_at"],
        "last_login_at": row["last_login_at"],
    }


def count_users() -> int:
    with _lock, db.conn() as c:
        row = c.execute("SELECT COUNT(*) AS n FROM hub_user").fetchone()
        return int(row["n"] if row else 0)


def login_enabled() -> bool:
    """库里有没有可登录的账号。表还没建（首次启动前）时按"没有"处理，不抛。"""
    try:
        return count_users() > 0
    except Exception:
        return False


def count_admins(only_enabled: bool = True) -> int:
    clause = " WHERE role='admin'" + (" AND enabled=1" if only_enabled else "")
    with _lock, db.conn() as c:
        row = c.execute("SELECT COUNT(*) AS n FROM hub_user" + clause).fetchone()
        return int(row["n"] if row else 0)


def _get_row(uid: int):
    with _lock, db.conn() as c:
        return c.execute("SELECT * FROM hub_user WHERE id=?", (uid,)).fetchone()


def get_user(uid: int) -> dict | None:
    row = _get_row(uid)
    return _public(row) if row else None


def find_by_username(username: str):
    with _lock, db.conn() as c:
        return c.execute(
            "SELECT * FROM hub_user WHERE username=? COLLATE NOCASE", ((username or "").strip(),)
        ).fetchone()


def list_users() -> list[dict]:
    with _lock, db.conn() as c:
        rows = c.execute(
            "SELECT * FROM hub_user ORDER BY role='admin' DESC, username").fetchall()
    return [_public(r) for r in rows]


def create_user(username: str, password: str, role: str = DEFAULT_ROLE,
                display_name: str = "", must_change: bool = False) -> dict:
    name = _check_username(username)
    check_password_strength(password)
    r = _check_role(role)
    now = _iso(_now())
    with _lock, db.conn() as c:
        if c.execute("SELECT 1 FROM hub_user WHERE username=? COLLATE NOCASE", (name,)).fetchone():
            raise UserError(409, f"用户名 {name} 已存在")
        cur = c.execute(
            "INSERT INTO hub_user(username, password_hash, role, display_name, enabled,"
            " must_change_password, created_at, updated_at) VALUES(?,?,?,?,1,?,?,?)",
            (name, hash_password(password), r, (display_name or "").strip(), 1 if must_change else 0, now, now),
        )
        uid = cur.lastrowid
    return get_user(uid) or {}


def _drop_sessions(c, uid: int) -> None:
    c.execute("DELETE FROM hub_session WHERE user_id=?", (uid,))


def patch_user(uid: int, *, actor_id: int | None = None, role: str | None = None,
               enabled: bool | None = None, display_name: str | None = None,
               password: str | None = None) -> dict:
    row = _get_row(uid)
    if not row:
        raise UserError(404, "用户不存在")
    if actor_id is not None and uid == actor_id:
        if role is not None and _check_role(role) != row["role"]:
            raise UserError(400, "不能修改自己的角色")
        if enabled is False:
            raise UserError(400, "不能停用自己的账号")
    new_role = _check_role(role) if role is not None else row["role"]
    new_enabled = row["enabled"] if enabled is None else (1 if enabled else 0)
    if password is not None:
        check_password_strength(password)
    losing_admin = row["role"] == "admin" and (new_role != "admin" or new_enabled == 0)
    if losing_admin and count_admins() <= 1:
        raise UserError(400, "至少要保留一个启用中的管理员")

    now = _iso(_now())
    with _lock, db.conn() as c:
        c.execute(
            "UPDATE hub_user SET role=?, enabled=?, display_name=?, updated_at=? WHERE id=?",
            (new_role, new_enabled,
             row["display_name"] if display_name is None else (display_name or "").strip(),
             now, uid),
        )
        if password is not None:
            c.execute(
                "UPDATE hub_user SET password_hash=?, must_change_password=0 WHERE id=?",
                (hash_password(password), uid))
        if new_enabled == 0 or password is not None:
            # 停用或重置密码后，旧会话立刻失效，避免"已经踢了人但浏览器还能用"
            _drop_sessions(c, uid)
    return get_user(uid) or {}


def delete_user(uid: int, *, actor_id: int | None = None) -> None:
    row = _get_row(uid)
    if not row:
        raise UserError(404, "用户不存在")
    if actor_id is not None and uid == actor_id:
        raise UserError(400, "不能删除自己的账号")
    if row["role"] == "admin" and count_admins(only_enabled=False) <= 1:
        raise UserError(400, "至少要保留一个管理员")
    with _lock, db.conn() as c:
        _drop_sessions(c, uid)
        c.execute("DELETE FROM hub_user WHERE id=?", (uid,))


def set_password(uid: int, password: str) -> None:
    check_password_strength(password)
    if not _get_row(uid):
        raise UserError(404, "用户不存在")
    with _lock, db.conn() as c:
        c.execute("UPDATE hub_user SET password_hash=?, must_change_password=0, updated_at=? WHERE id=?",
                  (hash_password(password), _iso(_now()), uid))


# ---------------- 会话 ----------------

def _issue_session(c, uid: int, ip: str, ua: str) -> tuple[str, str]:
    token = secrets.token_urlsafe(32)
    now = _now()
    expires = now + timedelta(hours=SESSION_HOURS)
    c.execute(
        "INSERT INTO hub_session(token_hash, user_id, created_at, last_seen_at, expires_at, ip, user_agent)"
        " VALUES(?,?,?,?,?,?,?)",
        (token_hash(token), uid, _iso(now), _iso(now), _iso(expires), (ip or "")[:64], (ua or "")[:200]),
    )
    return token, _iso(expires)


def resolve_session(token: str) -> dict | None:
    """按会话令牌反查身份；过期、停用、用户已删都会清掉会话并返回 None。

    命中后做滑动续期：闲着不用超过有效期即失效，持续使用则一直续，绝对上限 30 天。
    """
    if not token:
        return None
    th = token_hash(token)
    now = _now()
    try:
        with _lock, db.conn() as c:
            row = c.execute(
                "SELECT s.token_hash, s.created_at, s.last_seen_at, s.expires_at,"
                " u.id, u.username, u.role, u.display_name, u.enabled, u.must_change_password"
                " FROM hub_session s JOIN hub_user u ON u.id = s.user_id WHERE s.token_hash=?",
                (th,),
            ).fetchone()
            if not row:
                return None
            expires = _parse(row["expires_at"])
            created = _parse(row["created_at"]) or now
            if not row["enabled"] or not expires or expires <= now:
                c.execute("DELETE FROM hub_session WHERE token_hash=?", (th,))
                return None
            hard_cap = created + timedelta(days=SESSION_MAX_DAYS)
            last_seen = _parse(row["last_seen_at"]) or now
            if (now - last_seen).total_seconds() >= TOUCH_SECONDS:
                new_expires = min(now + timedelta(hours=SESSION_HOURS), hard_cap)
                if new_expires <= now:
                    c.execute("DELETE FROM hub_session WHERE token_hash=?", (th,))
                    return None
                c.execute("UPDATE hub_session SET last_seen_at=?, expires_at=? WHERE token_hash=?",
                          (_iso(now), _iso(new_expires), th))
                expires = new_expires
    except Exception:
        # 表未建/库暂时不可用时当作没有会话：上层会回 401，而不是 500
        return None
    return {
        "user_id": row["id"],
        "name": row["username"],
        "role": row["role"],
        "display_name": row["display_name"] or "",
        "must_change_password": bool(row["must_change_password"]),
        "expires_at": _iso(expires),
    }


def logout(token: str) -> None:
    if not token:
        return
    with _lock, db.conn() as c:
        c.execute("DELETE FROM hub_session WHERE token_hash=?", (token_hash(token),))


def drop_sessions_of(uid: int) -> None:
    with _lock, db.conn() as c:
        _drop_sessions(c, uid)


# ---------------- 登录 ----------------

def _login_throttled(ip: str) -> bool:
    now = time.monotonic()
    with _login_lock:
        stamps = [t for t in _login_fails.get(ip, []) if now - t < LOGIN_WINDOW]
        if stamps:
            _login_fails[ip] = stamps
        else:
            _login_fails.pop(ip, None)
        return len(stamps) >= LOGIN_LIMIT and now - stamps[-1] < LOGIN_BLOCK


def _record_login_failure(ip: str) -> None:
    now = time.monotonic()
    with _login_lock:
        _login_fails.setdefault(ip, []).append(now)
        if len(_login_fails) > 1024:
            for key in [k for k, v in _login_fails.items() if not v or now - v[-1] > LOGIN_WINDOW]:
                _login_fails.pop(key, None)


def reset_throttle() -> None:
    with _login_lock:
        _login_fails.clear()


def login(username: str, password: str, ip: str = "", ua: str = "") -> dict:
    """账号密码换会话令牌。正确口令不受锁定影响，口令错才计失败。"""
    row = find_by_username(username)
    if not row or not verify_password(password, row["password_hash"]):
        if _login_throttled(ip):
            raise UserError(429, "登录失败次数过多，请稍后再试")
        _record_login_failure(ip)
        raise UserError(401, "账号或密码不正确")
    if not row["enabled"]:
        raise UserError(403, "账号已停用，请联系管理员")
    with _login_lock:
        _login_fails.pop(ip, None)
    with _lock, db.conn() as c:
        token, expires = _issue_session(c, row["id"], ip, ua)
        c.execute("UPDATE hub_user SET last_login_at=? WHERE id=?", (_iso(_now()), row["id"]))
    return {
        "token": token,
        "expires_at": expires,
        "user": {
            "id": row["id"],
            "name": row["username"],
            "role": row["role"],
            "display_name": row["display_name"] or "",
            "must_change_password": bool(row["must_change_password"]),
        },
    }


def change_own_password(uid: int, old: str, new: str, keep_token: str = "") -> None:
    row = _get_row(uid)
    if not row:
        raise UserError(404, "用户不存在")
    if not verify_password(old, row["password_hash"]):
        raise UserError(400, "原密码不正确")
    if hmac.compare_digest(old or "", new or ""):
        raise UserError(400, "新密码不能与原密码相同")
    check_password_strength(new)
    with _lock, db.conn() as c:
        c.execute("UPDATE hub_user SET password_hash=?, must_change_password=0, updated_at=? WHERE id=?",
                  (hash_password(new), _iso(_now()), uid))
        # 改完密码把其它会话踢掉，只留当前这个，避免旧设备继续挂着
        c.execute("DELETE FROM hub_session WHERE user_id=? AND token_hash<>?",
                  (uid, token_hash(keep_token)))


# ---------------- 首次初始化 ----------------

def _temp_password(length: int = 16) -> str:
    """生成临时口令：必须能过自己的强度校验（同时含字母和数字），否则建号会当场失败。"""
    alphabet = "abcdefghijkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ"
    digits = "23456789"
    rnd = secrets.SystemRandom()
    while True:
        chars = [rnd.choice(alphabet), rnd.choice(digits)]
        chars += [rnd.choice(alphabet + digits) for _ in range(max(2, length) - 2)]
        rnd.shuffle(chars)
        pwd = "".join(chars)
        try:
            check_password_strength(pwd)
        except UserError:
            continue
        return pwd


def seed_from_env() -> list[str]:
    """库里一个用户都没有时按环境变量建号；已有用户则完全不动库。

    - `DEPLOY_HUB_ADMIN_USER`（默认 admin）+ `DEPLOY_HUB_ADMIN_PASSWORD`
    - `DEPLOY_HUB_DEV_USERS`：逗号分隔的 `用户名:密码`，一次性建开发账户
    """
    if count_users() > 0:
        return []
    created: list[str] = []
    admin_user = (os.environ.get("DEPLOY_HUB_ADMIN_USER") or "admin").strip() or "admin"
    admin_pwd = os.environ.get("DEPLOY_HUB_ADMIN_PASSWORD") or ""
    if admin_pwd:
        create_user(admin_user, admin_pwd, "admin", "管理员")
        created.append(admin_user)
    else:
        generated = _temp_password()
        create_user(admin_user, generated, "admin", "管理员", must_change=True)
        print(f"[deploy-hub] 首次初始化：管理员 {admin_user} 临时密码 {generated}"
              f"（登录后请立即修改）", flush=True)
        created.append(admin_user)
    for item in (os.environ.get("DEPLOY_HUB_DEV_USERS") or "").split(","):
        item = item.strip()
        if not item or ":" not in item:
            continue
        name, _, pwd = item.partition(":")
        name, pwd = name.strip(), pwd.strip()
        if not name or not pwd or find_by_username(name):
            continue
        try:
            create_user(name, pwd, "operator", "开发")
            created.append(name)
        except UserError as exc:
            print(f"[deploy-hub] 开发账户 {name} 未创建：{exc.message}", flush=True)
    return created
