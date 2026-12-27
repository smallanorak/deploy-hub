"""服务健康总览：探测归类与缓存。

跑法：python -m unittest tests.test_health -v
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import health, main  # noqa: E402


def _svc(url="http://127.0.0.1:8080/health", unit=None):
    svc = {"name": "demo", "healthcheck": {"url": url, "expect_status": [200]}}
    if unit:
        svc["jar"] = {"service_name": unit}
    return svc


def _resp(status):
    return mock.Mock(status_code=status)


class HealthProbeCase(unittest.TestCase):
    def tearDown(self):
        health.clear_cache()

    def test_no_url_is_unknown(self):
        info = health.probe({"name": "x"})
        self.assertEqual(info["state"], "unknown")
        self.assertIsNone(info["http_status"])

    def test_archived_not_probed(self):
        with mock.patch.object(health.httpx, "get") as get:
            info = health.probe({"name": "x", "archived": True})
        self.assertEqual(info["state"], "archived")
        self.assertIsNone(info["http_status"])
        get.assert_not_called()

    def test_http_ok_is_healthy(self):
        with mock.patch.object(health.httpx, "get", return_value=_resp(200)):
            info = health.probe(_svc())
        self.assertEqual(info["state"], "healthy")
        self.assertEqual(info["http_status"], 200)

    def test_http_status_not_match_is_degraded(self):
        with mock.patch.object(health.httpx, "get", return_value=_resp(500)):
            info = health.probe(_svc())
        self.assertEqual(info["state"], "degraded")

    def test_connect_error_is_degraded(self):
        with mock.patch.object(health.httpx, "get", side_effect=httpx.ConnectError("refused")):
            info = health.probe(_svc())
        self.assertEqual(info["state"], "degraded")

    def test_timeout_is_degraded(self):
        with mock.patch.object(health.httpx, "get", side_effect=httpx.ConnectTimeout("slow")):
            info = health.probe(_svc())
        self.assertEqual(info["state"], "degraded")

    def test_unit_inactive_beats_http_ok(self):
        with mock.patch.object(health, "_systemd_active", return_value=False):
            info = health.probe(_svc(unit="demo"))
        self.assertEqual(info["state"], "degraded")
        self.assertIn("非 active", info["detail"])

    def test_unit_active_and_http_ok(self):
        with mock.patch.object(health, "_systemd_active", return_value=True), \
             mock.patch.object(health.httpx, "get", return_value=_resp(200)):
            info = health.probe(_svc(unit="demo"))
        self.assertEqual(info["state"], "healthy")

    def test_unknown_exception_category(self):
        with mock.patch.object(health.httpx, "get", side_effect=ValueError("boom")):
            info = health.probe(_svc())
        self.assertEqual(info["state"], "unknown")

    def test_cache_reuses_result(self):
        calls = {"n": 0}
        def fake_get(*a, **k):
            calls["n"] += 1
            return _resp(200)
        with mock.patch.object(health.httpx, "get", side_effect=fake_get):
            health.probe_cached(_svc())
            health.probe_cached(_svc())
        self.assertEqual(calls["n"], 1)

    def test_list_services_carries_health(self):
        from app.settings import settings
        orig_raw = settings.raw
        settings.raw = {"services": [{"name": "a"}, {"name": "b"}]}
        try:
            with mock.patch.object(health, "probe_cached",
                                   return_value={"state": "healthy", "detail": "HTTP 200",
                                                 "checked_at": "t", "http_status": 200}):
                out = main.list_services()
        finally:
            settings.raw = orig_raw
        self.assertEqual(len(out), 2)
        for svc in out:
            self.assertIn("health", svc)
            self.assertEqual(svc["health"]["state"], "healthy")


if __name__ == "__main__":
    unittest.main()
