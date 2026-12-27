"""账号密码登录与用户管理测试：哈希、会话、限流、内聚保护、与令牌管线打通。

跑法：python -m unittest tests.test_users -v
"""
from __future__ import annotations

import os
import sys
import tempfile
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi import HTTPException  # noqa: E402

from app import auth, db, users  # noqa: E402
from app.settings import settings  # noqa: E402


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


class _Req:
    """只满足 auth.resolve / client_ip 需要的字段，避免拉全套 Starlette 依赖。"""

    def __init__(self, token: str = "", ip: str = "10.0.0.1", xff: str = ""):
        headers = {}
        if token:
            headers["authorization"] = "Bearer " + token
        if xff:
            headers["x-forwarded-for"] = xff
        self.headers = headers
        self.client = types.SimpleNamespace(host=ip)


class UsersBase(unittest.TestCase):
    def setUp(self):
        self._orig_db = db._db_path
        self._orig_settings = settings.raw, settings.token
        self.tmp = Path(tempfile.mkdtemp(prefix="dh-users-"))
        db._db_path = self.tmp / "deploys.db"
        db.init_db()
        users.init_db()
        users.reset_throttle()
        auth.reset_throttle()
        settings.raw = {"server": {}}
        settings.token = ""
        adm = users.create_user("root", "Root12345", "admin", "管理员")
        self.admin_id = adm["id"]
        dev = users.create_user("dev01", "Dev012345", "operator", "开发")
        self.dev_id = dev["id"]

    def tearDown(self):
        db._db_path = self._orig_db
        settings.raw, settings.token = self._orig_settings
        users.reset_throttle()
        auth.reset_throttle()


class PasswordCase(UsersBase):
    def test_hash_roundtrip_and_salt(self):
        h1 = users.hash_password("Abcd1234")
        h2 = users.hash_password("Abcd1234")
        self.assertTrue(h1.startswith("pbkdf2_sha256$"))
        self.assertNotEqual(h1, h2)  # 加盐随机，同一口令两次哈希不同
        self.assertTrue(users.verify_password("Abcd1234", h1))
        self.assertFalse(users.verify_password("Abcd12345", h1))

    def test_verify_rejects_garbage(self):
        for bad in ("", "plain", "pbkdf2_sha256$x$y", "pbkdf2_sha256$1$aa$bb"):
            self.assertFalse(users.verify_password("Abcd1234", bad))

    def test_strength_rules(self):
        for bad in ("Abc123", "abcdefgh", "12345678", "a" * 128 + "1"):
            with self.assertRaises(users.UserError) as ctx:
                users.check_password_strength(bad)
            self.assertEqual(ctx.exception.status, 400)
        users.check_password_strength("Abcd1234")
        users.check_password_strength("a" * 127 + "1")  # 128 位上限内

    def test_username_rules(self):
        for bad in ("ab", "a b", "汉字", "a" * 33, "-lead", ""):
            with self.assertRaises(users.UserError):
                users.create_user(bad, "Abcd1234")
        self.assertEqual(users.create_user("Dev_2", "Abcd1234")["username"], "Dev_2")

    def test_duplicate_username_is_case_insensitive(self):
        with self.assertRaises(users.UserError) as ctx:
            users.create_user("DEV01", "Abcd1234")
        self.assertEqual(ctx.exception.status, 409)


class CreateAndSeedCase(UsersBase):
    def test_default_role_and_public_fields(self):
        u = users.create_user("ops", "Ops123456")
        self.assertEqual(u["role"], "operator")
        self.assertTrue(u["enabled"])
        self.assertFalse(u["must_change_password"])
        self.assertNotIn("password_hash", u)

    def test_list_puts_admin_first(self):
        names = [u["username"] for u in users.list_users()]
        self.assertEqual(names[0], "root")
        self.assertIn("dev01", names)

    def test_seed_builds_admin_and_two_devs(self):
        with mock.patch.object(db, "_db_path", self.tmp / "fresh.db"):
            db.init_db()
            users.init_db()
            env = {
                "DEPLOY_HUB_ADMIN_USER": "boss",
                "DEPLOY_HUB_ADMIN_PASSWORD": "Boss123456",
                "DEPLOY_HUB_DEV_USERS": "devA:DevA12345,devB:DevB12345",
            }
            with mock.patch.dict(os.environ, env, clear=False):
                created = users.seed_from_env()
            self.assertEqual(created, ["boss", "devA", "devB"])
            roles = {u["username"]: u["role"] for u in users.list_users()}
            self.assertEqual(roles, {"boss": "admin", "devA": "operator", "devB": "operator"})
            # 已有用户后不再种，避免二次启动重复建号
            with mock.patch.dict(os.environ, env, clear=False):
                self.assertEqual(users.seed_from_env(), [])

    def test_seed_without_admin_password_marks_must_change(self):
        with mock.patch.object(db, "_db_path", self.tmp / "fresh2.db"):
            db.init_db()
            users.init_db()
            env = {"DEPLOY_HUB_ADMIN_USER": "", "DEPLOY_HUB_ADMIN_PASSWORD": ""}
            with mock.patch.dict(os.environ, env, clear=False):
                users.seed_from_env()
            admins = [u for u in users.list_users() if u["role"] == "admin"]
            self.assertEqual(len(admins), 1)
            self.assertEqual(admins[0]["username"], "admin")
            self.assertTrue(admins[0]["must_change_password"])


class LoginCase(UsersBase):
    def test_login_returns_session_token(self):
        data = users.login("dev01", "Dev012345", ip="1.1.1.1")
        self.assertTrue(data["token"])
        self.assertEqual(data["user"]["role"], "operator")
        sess = users.resolve_session(data["token"])
        self.assertEqual(sess["name"], "dev01")
        self.assertEqual(sess["role"], "operator")

    def test_session_table_stores_hash_only(self):
        token = users.login("dev01", "Dev012345", ip="1.1.1.1")["token"]
        with db.conn() as c:
            rows = c.execute("SELECT token_hash FROM hub_session").fetchall()
        stored = [r["token_hash"] for r in rows]
        self.assertEqual(len(stored), 1)
        self.assertNotEqual(stored[0], token)
        self.assertEqual(stored[0], users.token_hash(token))
        self.assertEqual(len(stored[0]), 64)

    def test_wrong_password_and_unknown_user(self):
        for name, pwd in (("dev01", "wrongpass1"), ("nobody", "whatever12")):
            with self.assertRaises(users.UserError) as ctx:
                users.login(name, pwd, ip="2.2.2.2")
            self.assertEqual(ctx.exception.status, 401)
        self.assertEqual(users.login("dev01", "Dev012345", ip="2.2.2.2")["user"]["name"], "dev01")

    def test_disabled_account_cannot_login(self):
        users.patch_user(self.dev_id, actor_id=self.admin_id, enabled=False)
        with self.assertRaises(users.UserError) as ctx:
            users.login("dev01", "Dev012345", ip="3.3.3.3")
        self.assertEqual(ctx.exception.status, 403)

    def test_throttle_limits_wrong_password_but_right_one_passes(self):
        ip = "9.9.9.9"
        for _ in range(users.LOGIN_LIMIT):
            with self.assertRaises(users.UserError):
                users.login("dev01", "badpass123", ip=ip)
        with self.assertRaises(users.UserError) as ctx:
            users.login("dev01", "badpass123", ip=ip)
        self.assertEqual(ctx.exception.status, 429)
        # 正确口令不受锁定影响，否则人被锁住只能干等
        self.assertTrue(users.login("dev01", "Dev012345", ip=ip)["token"])

    def test_success_resets_failure_counter(self):
        ip = "8.8.8.8"
        for _ in range(users.LOGIN_LIMIT - 1):
            with self.assertRaises(users.UserError):
                users.login("dev01", "badpass123", ip=ip)
        users.login("dev01", "Dev012345", ip=ip)
        for _ in range(users.LOGIN_LIMIT - 1):
            with self.assertRaises(users.UserError) as ctx:
                users.login("dev01", "badpass123", ip=ip)
            self.assertEqual(ctx.exception.status, 401)  # 计数被清零，不会触发 429


class SessionCase(UsersBase):
    def _session(self, ip="7.7.7.7"):
        return users.login("dev01", "Dev012345", ip=ip)["token"]

    def test_expired_session_is_dropped(self):
        token = self._session()
        past = _iso(datetime.now(timezone.utc) - timedelta(minutes=1))
        with db.conn() as c:
            c.execute("UPDATE hub_session SET expires_at=? WHERE token_hash=?", (past, users.token_hash(token)))
        self.assertIsNone(users.resolve_session(token))
        with db.conn() as c:
            self.assertIsNone(c.execute("SELECT 1 FROM hub_session WHERE token_hash=?",
                                        (users.token_hash(token),)).fetchone())

    def test_disabled_user_kills_session(self):
        token = self._session()
        users.patch_user(self.dev_id, actor_id=self.admin_id, enabled=False)
        self.assertIsNone(users.resolve_session(token))

    def test_logout_drops_session(self):
        token = self._session()
        users.logout(token)
        self.assertIsNone(users.resolve_session(token))

    def test_sliding_renewal_extends_expiry(self):
        token = self._session()
        old_exp = _iso(datetime.now(timezone.utc) + timedelta(hours=1))
        old_seen = _iso(datetime.now(timezone.utc) - timedelta(minutes=5))
        with db.conn() as c:
            c.execute("UPDATE hub_session SET expires_at=?, last_seen_at=? WHERE token_hash=?",
                      (old_exp, old_seen, users.token_hash(token)))
        sess = users.resolve_session(token)
        self.assertIsNotNone(sess)
        self.assertGreater(sess["expires_at"], old_exp)

    def test_hard_cap_30_days_stops_forever_session(self):
        token = self._session()
        created = _iso(datetime.now(timezone.utc) - timedelta(days=40))
        seen = _iso(datetime.now(timezone.utc) - timedelta(minutes=5))
        with db.conn() as c:
            c.execute("UPDATE hub_session SET created_at=?, last_seen_at=? WHERE token_hash=?",
                      (created, seen, users.token_hash(token)))
        self.assertIsNone(users.resolve_session(token))


class AdminOpsCase(UsersBase):
    def test_cannot_disable_or_demote_self(self):
        with self.assertRaises(users.UserError) as ctx:
            users.patch_user(self.admin_id, actor_id=self.admin_id, enabled=False)
        self.assertEqual(ctx.exception.status, 400)
        with self.assertRaises(users.UserError) as ctx2:
            users.patch_user(self.admin_id, actor_id=self.admin_id, role="operator")
        self.assertEqual(ctx2.exception.status, 400)

    def test_keep_at_least_one_enabled_admin(self):
        with self.assertRaises(users.UserError) as ctx:
            users.patch_user(self.admin_id, actor_id=self.dev_id, enabled=False)
        self.assertEqual(ctx.exception.status, 400)
        self.assertIn("管理员", ctx.exception.message)
        # 另建一个管理员后，停用旧管理员就允许了
        other = users.create_user("root2", "Root212345", "admin")
        users.patch_user(self.admin_id, actor_id=other["id"], enabled=True)
        users.patch_user(other["id"], actor_id=self.admin_id, enabled=False)
        self.assertEqual(users.count_admins(), 1)

    def test_disable_and_password_reset_drop_sessions(self):
        token = users.login("dev01", "Dev012345", ip="5.5.5.5")["token"]
        users.patch_user(self.dev_id, actor_id=self.admin_id, enabled=False)
        self.assertIsNone(users.resolve_session(token))
        users.patch_user(self.dev_id, actor_id=self.admin_id, enabled=True)
        token2 = users.login("dev01", "Dev012345", ip="5.5.5.5")["token"]
        users.patch_user(self.dev_id, actor_id=self.admin_id, password="NewPass123")
        self.assertIsNone(users.resolve_session(token2))
        self.assertTrue(users.login("dev01", "NewPass123", ip="5.5.5.5")["token"])

    def test_delete_guards(self):
        with self.assertRaises(users.UserError) as ctx:
            users.delete_user(self.admin_id, actor_id=self.admin_id)
        self.assertEqual(ctx.exception.status, 400)
        with self.assertRaises(users.UserError) as ctx2:
            users.delete_user(9999)
        self.assertEqual(ctx2.exception.status, 404)
        # 唯一的管理员不能被删
        with self.assertRaises(users.UserError) as ctx3:
            users.delete_user(self.admin_id, actor_id=self.dev_id)
        self.assertEqual(ctx3.exception.status, 400)
        token = users.login("dev01", "Dev012345", ip="6.6.6.6")["token"]
        users.delete_user(self.dev_id, actor_id=self.admin_id)
        self.assertIsNone(users.get_user(self.dev_id))
        self.assertIsNone(users.resolve_session(token))

    def test_change_own_password(self):
        token_keep = users.login("dev01", "Dev012345", ip="4.4.4.4")["token"]
        token_other = users.login("dev01", "Dev012345", ip="4.4.4.5")["token"]
        with self.assertRaises(users.UserError) as ctx:
            users.change_own_password(self.dev_id, "wrongpass1", "NewPass123")
        self.assertEqual(ctx.exception.status, 400)
        with self.assertRaises(users.UserError) as ctx2:
            users.change_own_password(self.dev_id, "Dev012345", "Dev012345")
        self.assertEqual(ctx2.exception.status, 400)
        users.change_own_password(self.dev_id, "Dev012345", "NewPass123", keep_token=token_keep)
        # 原密码失效、新密码可用
        with self.assertRaises(users.UserError):
            users.login("dev01", "Dev012345", ip="4.4.4.6")
        self.assertTrue(users.login("dev01", "NewPass123", ip="4.4.4.6")["token"])
        # 其它会话被踢，当前会话保留
        self.assertIsNone(users.resolve_session(token_other))
        self.assertIsNotNone(users.resolve_session(token_keep))


class AuthBridgeCase(UsersBase):
    def test_login_channel_alone_requires_auth(self):
        self.assertEqual(settings.token, "")
        self.assertEqual(auth.users(), [])
        self.assertTrue(auth.auth_required())

    def test_session_token_resolves_to_session_user(self):
        token = users.login("dev01", "Dev012345", ip="1.2.3.4")["token"]
        user = auth.resolve(_Req(token))
        self.assertEqual(user.name, "dev01")
        self.assertEqual(user.role, "operator")
        self.assertEqual(user.source, "session")
        self.assertFalse(auth.can(user, "admin"))
        self.assertTrue(auth.can(user, "operator"))

    def test_anonymous_and_bad_token(self):
        with self.assertRaises(HTTPException) as ctx:
            auth.resolve(_Req(""))
        self.assertEqual(ctx.exception.status_code, 401)
        with self.assertRaises(HTTPException) as ctx2:
            auth.resolve(_Req("not-a-session-token"))
        self.assertEqual(ctx2.exception.status_code, 401)

    def test_env_token_still_works_alongside_accounts(self):
        settings.token = "envtok1234567890"
        self.assertEqual(auth.resolve(_Req("envtok1234567890")).role, "admin")
        token = users.login("dev01", "Dev012345", ip="1.2.3.5")["token"]
        self.assertEqual(auth.resolve(_Req(token)).name, "dev01")


if __name__ == "__main__":
    unittest.main()
