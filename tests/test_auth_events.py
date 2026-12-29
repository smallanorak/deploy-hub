"""鉴权与事件广播测试：只看配置就算身份、慢订阅者不阻塞发布。

跑法：python -m unittest tests.test_auth_events -v
"""
from __future__ import annotations

import asyncio
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi import HTTPException  # noqa: E402

from app import auth, events  # noqa: E402
from app.settings import settings  # noqa: E402


class AuthCase(unittest.TestCase):
    def setUp(self):
        self._raw, self._token = settings.raw, settings.token

    def tearDown(self):
        settings.raw, settings.token = self._raw, self._token

    def test_users_only_still_requires_auth(self):
        """只配 users、不设 DEPLOY_HUB_TOKEN 时同样需要登录，前端要露出令牌框。"""
        settings.token = ""
        settings.raw = {"server": {"users": [{"name": "ops", "token": "t1", "role": "operator"}]}}
        self.assertTrue(auth.auth_required())

    def test_nothing_configured_is_closed_by_default(self):
        """fail-closed：三个入口都没配置且未显式放开时，仍要求鉴权，匿名请求被 401 拒绝。"""
        settings.token = ""
        settings.raw = {"server": {}}
        orig = auth.user_store.login_enabled
        auth.user_store.login_enabled = lambda: False
        orig_env = os.environ.pop("DEPLOY_HUB_ALLOW_ANON", None)
        try:
            self.assertTrue(auth.auth_required())
            with self.assertRaises(HTTPException) as ctx:
                auth.resolve(_Req(""))
            self.assertEqual(ctx.exception.status_code, 401)
        finally:
            auth.user_store.login_enabled = orig
            if orig_env is not None:
                os.environ["DEPLOY_HUB_ALLOW_ANON"] = orig_env

    def test_allow_anon_env_opens_anonymous_admin(self):
        """本地开发显式设置 DEPLOY_HUB_ALLOW_ANON=1 时才恢复匿名 admin。"""
        settings.token = ""
        settings.raw = {"server": {}}
        orig = auth.user_store.login_enabled
        auth.user_store.login_enabled = lambda: False
        orig_env = os.environ.get("DEPLOY_HUB_ALLOW_ANON")
        os.environ["DEPLOY_HUB_ALLOW_ANON"] = "1"
        try:
            self.assertFalse(auth.auth_required())
            self.assertEqual(auth.resolve(_Req("")).name, "anonymous")
        finally:
            auth.user_store.login_enabled = orig
            if orig_env is None:
                os.environ.pop("DEPLOY_HUB_ALLOW_ANON", None)
            else:
                os.environ["DEPLOY_HUB_ALLOW_ANON"] = orig_env

    def test_db_accounts_alone_still_requires_auth(self):
        """库里有账号密码用户（未配 env 令牌与 users）时同样要鉴权。"""
        settings.token = ""
        settings.raw = {"server": {}}
        orig = auth.user_store.login_enabled
        auth.user_store.login_enabled = lambda: True
        try:
            self.assertTrue(auth.auth_required())
        finally:
            auth.user_store.login_enabled = orig

    def test_unknown_role_falls_back_to_admin(self):
        settings.raw = {"server": {"users": [{"name": "x", "token": "t", "role": "root"}]}}
        self.assertEqual(auth.users()[0]["role"], "admin")

    def test_match_is_by_token(self):
        settings.token = ""
        settings.raw = {"server": {"users": [
            {"name": "a", "token": "ta", "role": "viewer"},
            {"name": "b", "token": "tb", "role": "operator"}]}}
        self.assertEqual(auth._match("tb").name, "b")
        self.assertIsNone(auth._match("tc"))

    def test_env_token_is_admin_fallback(self):
        settings.token = "envtok"
        settings.raw = {"server": {"users": [{"name": "a", "token": "ta", "role": "viewer"}]}}
        self.assertEqual(auth._match("envtok").role, "admin")

    def test_role_hierarchy(self):
        """require("viewer") 不能让 admin 进不来，这是最容易写错的方向。"""
        self.assertTrue(auth.can(auth.User("x", "admin"), "viewer"))
        self.assertTrue(auth.can(auth.User("x", "operator"), "viewer"))
        self.assertFalse(auth.can(auth.User("x", "viewer"), "operator"))
        self.assertFalse(auth.can(auth.User("x", "operator"), "admin"))


class _Req:
    """最小 Request 替身：resolve 只用到 headers。"""

    def __init__(self, token: str) -> None:
        self.headers = {"authorization": f"Bearer {token}"} if token else {}
        self.client = None


class _Peer:
    def __init__(self, host: str) -> None:
        self.host = host


class _IpReq:
    def __init__(self, peer: str, xff: str = "", token: str | None = None) -> None:
        self.client = _Peer(peer)
        self.headers = {"x-forwarded-for": xff} if xff else {}
        if token is not None:
            self.headers["authorization"] = f"Bearer {token}"


class ClientIpCase(unittest.TestCase):
    def test_loopback_proxy_trusts_xff(self):
        """经 nginx（本机回环）转发时，取 XFF 最后一跳作为来源 IP。"""
        self.assertEqual(auth.client_ip(_IpReq("127.0.0.1", "198.51.100.7")), "198.51.100.7")

    def test_multi_hop_takes_last(self):
        self.assertEqual(auth.client_ip(_IpReq("::1", "10.0.0.1, 198.51.100.7")), "198.51.100.7")

    def test_direct_peer_cannot_spoof_xff(self):
        """直连 9900 端口自带 XFF 不算数，否则能绕过 webhook allow_ips。"""
        self.assertEqual(auth.client_ip(_IpReq("203.0.113.5", "198.51.100.7")), "203.0.113.5")

    def test_no_xff_uses_peer(self):
        self.assertEqual(auth.client_ip(_IpReq("127.0.0.1")), "127.0.0.1")


class ThrottleCase(unittest.TestCase):
    def setUp(self):
        self._raw, self._token = settings.raw, settings.token
        settings.token = ""
        settings.raw = {"server": {"users": [{"name": "ops", "token": "good", "role": "operator"}]}}
        auth.reset_throttle()

    def tearDown(self):
        settings.raw, settings.token = self._raw, self._token
        auth.reset_throttle()

    def test_repeated_failures_get_throttled(self):
        for _ in range(auth.FAIL_LIMIT):
            with self.assertRaises(HTTPException) as ctx:
                auth.resolve(_IpReq("198.51.100.9", token="bad"))
            self.assertEqual(ctx.exception.status_code, 401)
        with self.assertRaises(HTTPException) as ctx:
            auth.resolve(_IpReq("198.51.100.9", token="bad"))
        self.assertEqual(ctx.exception.status_code, 429)

    def test_other_ip_not_affected(self):
        for _ in range(auth.FAIL_LIMIT):
            with self.assertRaises(HTTPException):
                auth.resolve(_IpReq("198.51.100.9", token="bad"))
        # 换一个 IP 仍可正常鉴权
        req = _IpReq("203.0.113.1", token="good")
        self.assertEqual(auth.resolve(req).name, "ops")

    def test_anonymous_requests_never_get_locked(self):
        """没带令牌不算爆破：前端空令牌轮询多少次都只回 401，不能把自己锁成 429。"""
        for _ in range(auth.FAIL_LIMIT * 3):
            with self.assertRaises(HTTPException) as ctx:
                auth.resolve(_IpReq("198.51.100.20"))
            self.assertEqual(ctx.exception.status_code, 401)
        self.assertNotIn("198.51.100.20", auth._fails)

    def test_correct_token_passes_through_lock(self):
        """被错误尝试锁住后，拿到正确令牌应立刻放行，而不是跟着干等 5 分钟。"""
        for _ in range(auth.FAIL_LIMIT):
            with self.assertRaises(HTTPException):
                auth.resolve(_IpReq("198.51.100.21", token="bad"))
        with self.assertRaises(HTTPException) as ctx:
            auth.resolve(_IpReq("198.51.100.21", token="bad"))
        self.assertEqual(ctx.exception.status_code, 429)
        self.assertEqual(auth.resolve(_IpReq("198.51.100.21", token="good")).name, "ops")
        # 放行后失败计数清零，后续不会再被上一轮的失败拖累
        self.assertNotIn("198.51.100.21", auth._fails)


class EventCase(unittest.IsolatedAsyncioTestCase):
    async def test_publish_does_not_block_on_full_queue(self):
        q = await events.subscribe("d1")
        for i in range(q.maxsize):
            q.put_nowait({"event": "line", "data": i})
        # 队列已满：publish 必须立刻返回，不能把发布线程挂住
        await asyncio.wait_for(events.publish("d1", "line", "overflow"), timeout=1.0)
        self.assertEqual(q.qsize(), q.maxsize)
        await events.unsubscribe("d1", q)
        self.assertNotIn("d1", events._subscribers)

    async def test_unsubscribe_cleans_key(self):
        q = await events.subscribe("d2")
        await events.unsubscribe("d2", q)
        self.assertNotIn("d2", events._subscribers)


class ReloadCase(unittest.TestCase):
    def setUp(self):
        self._raw = settings.raw

    def tearDown(self):
        settings.raw = self._raw
        settings._refresh_runtime()

    def test_reload_refreshes_runtime_limits(self):
        old = settings.queue_max
        settings.raw = {"server": {"queue_max": old + 7}}
        settings._refresh_runtime()
        self.assertEqual(settings.queue_max, old + 7)


if __name__ == "__main__":
    unittest.main()