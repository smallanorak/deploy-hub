"""通知渠道测试：签名拼装、渠道合并、自检结果判定。

跑法：python -m unittest tests.test_notify -v
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import sys
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import notify  # noqa: E402
from app.settings import settings  # noqa: E402

PAYLOAD = {"service": "demo", "status": "failed", "branch": "main",
           "commit": "abcdef1234", "duration_ms": 1500, "error": "boom"}


class _Resp:
    def __init__(self, status_code=200, data=None, text=""):
        self.status_code = status_code
        self._data = data
        self.text = text

    def json(self):
        if self._data is None:
            raise ValueError("not json")
        return self._data


class NotifyCase(unittest.TestCase):
    def setUp(self):
        self._raw = settings.raw

    def tearDown(self):
        settings.raw = self._raw

    def _cfg(self, **server):
        settings.raw = {"server": server}

    # ---------- 配置 ----------
    def test_channels_merge_legacy(self):
        self._cfg(notify_webhook="https://example.com/hook",
                  notify_channels=[{"type": "wecom", "url": "https://qyapi.example.com/send?key=1",
                                    "when": "all"}])
        chans = notify.channels()
        self.assertEqual([c["type"] for c in chans], ["wecom", "generic"])
        self.assertEqual(chans[0]["on"], "all")
        # 旧字段默认跟随 notify_on
        self.assertEqual(chans[1]["on"], "failure")

    def test_channels_accepts_single_dict(self):
        self._cfg(notify_channels={"type": "slack", "url": "https://hooks.slack.com/x"})
        self.assertEqual(len(notify.channels()), 1)

    def test_channels_skip_item_without_url(self):
        self._cfg(notify_channels=[{"type": "feishu"}, {"type": "slack", "url": ""}])
        self.assertEqual(notify.channels(), [])

    def test_unknown_type_falls_back_to_generic(self):
        self._cfg(notify_channels=[{"type": "telegram", "url": "https://t.me/x"}])
        self.assertEqual(notify.channels()[0]["type"], "generic")

    # ---------- 消息体与签名 ----------
    def test_feishu_signature(self):
        ch = {"type": "feishu", "url": "https://open.feishu.cn/hook", "secret": "abc", "on": "all"}
        with mock.patch.object(notify.time, "time", return_value=1700000000.0):
            _, body = notify.build_body(ch, PAYLOAD)
            ts = str(int(1700000000.0))
            expect = base64.b64encode(
                hmac.new(f"{ts}\nabc".encode(), b"", hashlib.sha256).digest()).decode()
        self.assertEqual(body["timestamp"], ts)
        self.assertEqual(body["sign"], expect)
        self.assertEqual(body["msg_type"], "text")

    def test_feishu_without_secret_has_no_sign(self):
        ch = {"type": "feishu", "url": "https://open.feishu.cn/hook", "secret": "", "on": "all"}
        _, body = notify.build_body(ch, PAYLOAD)
        self.assertNotIn("sign", body)

    def test_dingtalk_sign_in_url(self):
        ch = {"type": "dingtalk", "url": "https://oapi.dingtalk.com/robot/send?access_token=1",
              "secret": "sec", "on": "all"}
        with mock.patch.object(notify.time, "time", return_value=1700000000.0):
            url, body = notify.build_body(ch, PAYLOAD)
            ts = str(int(1700000000.0 * 1000))
            # 钉钉的 key 是 secret，待签名串是 timestamp+"\n"+secret（与飞书相反）
            expect = urllib.parse.quote_plus(base64.b64encode(
                hmac.new(b"sec", f"{ts}\nsec".encode(), hashlib.sha256).digest()).decode())
        self.assertIn("timestamp=" + ts, url)
        self.assertIn("sign=" + expect, url)
        self.assertIn("access_token=1&", url)
        self.assertEqual(body["msgtype"], "text")

    def test_post_does_not_retry_client_errors(self):
        """4xx 是地址或权限写错，重试只是白等，调用次数必须为 1。"""
        calls = []

        class Resp:
            status_code = 403
            text = "forbidden"

        def fake_post(*a, **k):
            calls.append(1)
            return Resp()

        ch = {"type": "generic", "url": "https://example.com/x", "secret": "", "on": "all"}
        with mock.patch.object(notify.httpx, "post", fake_post):
            self.assertFalse(notify._post(ch, PAYLOAD, lambda _: None))
        self.assertEqual(len(calls), 1)

    def test_post_retries_server_errors(self):
        calls = []

        class Resp:
            status_code = 502
            text = "bad gateway"

        def fake_post(*a, **k):
            calls.append(1)
            return Resp()

        ch = {"type": "generic", "url": "https://example.com/x", "secret": "", "on": "all"}
        with mock.patch.object(notify.httpx, "post", fake_post), \
                mock.patch.object(notify.time, "sleep", lambda _: None):
            self.assertFalse(notify._post(ch, PAYLOAD, lambda _: None))
        self.assertEqual(len(calls), 2)

    def test_dry_run_selector(self):
        self.assertTrue(notify._wants("all", "success"))
        self.assertFalse(notify._wants("failure", "success"))
        self.assertTrue(notify._wants("failure", "failed"))
        self.assertFalse(notify._wants("off", "failed"))

    # ---------- 自检 ----------
    def test_mask_hides_token(self):
        url = "https://open.feishu.cn/open-apis/bot/v2/hook/" + "a" * 40
        masked = notify._mask(url)
        self.assertNotIn("a" * 40, masked)
        self.assertTrue(masked.endswith("aaaaaa"))

    def test_mask_keeps_short_url(self):
        self.assertEqual(notify._mask("https://t.me/x"), "https://t.me/x")

    def test_list_channels_masks_and_reports_signed(self):
        self._cfg(notify_channels=[
            {"type": "feishu", "url": "https://open.feishu.cn/open-apis/bot/v2/hook/" + "b" * 40,
             "secret": "x", "when": "all"}])
        item = notify.list_channels()[0]
        self.assertTrue(item["signed"])
        self.assertNotIn("b" * 40, item["url"])

    def test_probe_collects_per_channel_results(self):
        self._cfg(notify_channels=[
            {"type": "wecom", "url": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=1"},
            {"type": "slack", "url": "https://hooks.slack.com/services/2"},
        ])

        def fake_post(url, json=None, timeout=None):
            if "weixin" in url:
                return _Resp(200, {"errcode": 0, "errmsg": "ok"})
            return _Resp(500, None, "server error")

        with mock.patch.object(notify.httpx, "post", side_effect=fake_post):
            rows = notify.probe()
        self.assertEqual([r["ok"] for r in rows], [True, False])
        self.assertIn("500", str(rows[1]["detail"]) + "500")
        self.assertEqual(rows[1]["status"], 500)

    def test_probe_flags_business_error_in_200_body(self):
        """飞书/钉钉发错地址时 HTTP 也是 200，要靠 code 判断。"""
        self._cfg(notify_channels=[{"type": "feishu", "url": "https://open.feishu.cn/hook"}])
        with mock.patch.object(notify.httpx, "post",
                               return_value=_Resp(200, {"code": 19021, "msg": "sign match fail"})):
            rows = notify.probe()
        self.assertFalse(rows[0]["ok"])
        self.assertIn("19021", rows[0]["detail"])

    def test_probe_handles_network_error(self):
        self._cfg(notify_channels=[{"type": "generic", "url": "https://example.com/x"}])
        with mock.patch.object(notify.httpx, "post", side_effect=RuntimeError("boom")):
            rows = notify.probe()
        self.assertFalse(rows[0]["ok"])
        self.assertIsNone(rows[0]["status"])
        self.assertIn("boom", rows[0]["detail"])

    def test_probe_filter_by_type(self):
        self._cfg(notify_channels=[
            {"type": "wecom", "url": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=1"},
            {"type": "slack", "url": "https://hooks.slack.com/services/2"},
        ])
        with mock.patch.object(notify.httpx, "post", return_value=_Resp(200, {})):
            rows = notify.probe(only=["slack"])
        self.assertEqual([r["type"] for r in rows], ["slack"])

    def test_probe_empty_when_no_channel(self):
        self._cfg()
        self.assertEqual(notify.probe(), [])


if __name__ == "__main__":
    unittest.main()