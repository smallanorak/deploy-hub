"""补齐三个节点：Gradle 构建 / 任意接口探活 / 结果通知。"""
from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import pipeline, runner as runner_mod  # noqa: E402
from app.runner import Runner, http_check, notify_wanted  # noqa: E402
from app.service_store import validate  # noqa: E402


def jar_svc(**extra):
    svc = {
        "name": "demo-jar",
        "deploy_type": "jar",
        "git": {"url": "https://example.com/demo.git", "branch": "main"},
        "build": {"command": "./gradlew build", "artifact": "build/libs/demo.jar"},
        "jar": {"runtime": "systemd", "service_name": "demo-jar"},
        "healthcheck": {"url": "http://127.0.0.1:8080/actuator/health"},
        "keep_count": 3,
    }
    svc.update(extra)
    return svc


def resp(status_code=200, text=""):
    return SimpleNamespace(status_code=status_code, text=text)


class GradleNodeCase(unittest.TestCase):
    def test_catalog_entry(self):
        spec = pipeline.NODE_CATALOG["build.gradle"]
        self.assertEqual(spec.zone, "build")
        self.assertEqual(spec.step, "build")
        keys = [p.key for p in spec.params]
        self.assertEqual(keys, ["tasks", "wrapper", "timeout_sec"])

    def test_sync_legacy_build_command(self):
        out = validate({
            "name": "demo-gradle",
            "git": {"url": "https://example.com/g.git", "branch": "main"},
            "stages": [
                {"type": "source.checkout"},
                {"type": "build.gradle", "params": {"tasks": "bootJar", "wrapper": "./gradlew",
                                                    "timeout_sec": "900"}},
                {"type": "deploy.jar", "params": {"runtime": "none", "artifact": "build/libs/a.jar"}},
            ],
        })
        self.assertEqual(out["build"]["command"], "./gradlew bootJar")
        self.assertEqual(out["build"]["timeout_sec"], 900)

    def test_gradle_wrapper_switch(self):
        svc = pipeline.apply_stage({"build": {}}, {"type": "build.gradle",
                                                   "params": {"tasks": "assemble",
                                                              "wrapper": "gradle",
                                                              "timeout_sec": ""}})
        self.assertEqual(svc["build"]["command"], "gradle assemble")

    def test_bad_enum_rejected(self):
        problems = pipeline.validate_stages([
            {"type": "source.checkout"},
            {"type": "build.gradle", "params": {"wrapper": "mvnw", "tasks": "build"}},
            {"type": "deploy.jar", "params": {"runtime": "none", "artifact": "a.jar"}},
        ], "jar")
        self.assertTrue(any("只能是" in p["message"] for p in problems if p["level"] == "error"))


class HttpCheckNodeCase(unittest.TestCase):
    def test_pass(self):
        with mock.patch("app.runner.httpx.request", return_value=resp(200, '{"ok":true}')):
            ok, msg = http_check({"url": "https://example.com/api/health"})
        self.assertTrue(ok, msg)
        self.assertIn("200", msg)

    def test_body_assertion(self):
        with mock.patch("app.runner.httpx.request", return_value=resp(200, "degraded")):
            ok, msg = http_check({"url": "https://example.com/api", "expect_body": "ok"})
        self.assertFalse(ok)
        self.assertIn("未包含", msg)

    def test_status_mismatch(self):
        with mock.patch("app.runner.httpx.request", return_value=resp(503, "")):
            ok, msg = http_check({"url": "https://example.com/api", "expect_status": "200"})
        self.assertFalse(ok)
        self.assertIn("503", msg)

    def test_network_error_and_empty_url(self):
        with mock.patch("app.runner.httpx.request", side_effect=RuntimeError("boom")):
            ok, msg = http_check({"url": "https://example.com/api"})
        self.assertFalse(ok)
        self.assertIn("请求失败", msg)
        ok, msg = http_check({"url": ""})
        self.assertFalse(ok)
        self.assertIn("为空", msg)

    def test_validates_url_scheme_and_required(self):
        problems = pipeline.validate_stages([
            {"type": "source.checkout"},
            {"type": "deploy.jar", "params": {"runtime": "none", "artifact": "a.jar"}},
            {"type": "check.http", "params": {"url": "example.com/api"}},
        ], "jar")
        msgs = [p["message"] for p in problems if p["level"] == "error"]
        self.assertTrue(any("格式不对" in m for m in msgs), msgs)
        problems = pipeline.validate_stages([
            {"type": "source.checkout"},
            {"type": "deploy.jar", "params": {"runtime": "none", "artifact": "a.jar"}},
            {"type": "check.http", "params": {}},
        ], "jar")
        self.assertTrue(any("请求地址" in p["message"] for p in problems
                            if p["level"] == "error"))

    def test_order_after_deploy(self):
        problems = pipeline.validate_stages([
            {"type": "source.checkout"},
            {"type": "check.http", "params": {"url": "https://example.com/api"}},
            {"type": "deploy.jar", "params": {"runtime": "none", "artifact": "a.jar"}},
        ], "jar")
        self.assertTrue(any("必须在部署节点之后" in p["message"] for p in problems))

    def test_http_check_silences_missing_health_warning(self):
        with_http = pipeline.validate_stages([
            {"type": "source.checkout"},
            {"type": "deploy.jar", "params": {"runtime": "none", "artifact": "a.jar"}},
            {"type": "check.http", "params": {"url": "https://example.com/api"}},
        ], "jar")
        self.assertFalse(any("健康检查" in p["message"] for p in with_http), with_http)
        without = pipeline.validate_stages([
            {"type": "source.checkout"},
            {"type": "deploy.jar", "params": {"runtime": "none", "artifact": "a.jar"}},
        ], "jar")
        self.assertTrue(any("健康检查或接口探活" in p["message"] for p in without), without)

    def test_handler_rolls_back_when_check_fails(self):
        stage = {"type": "check.http", "params": {"url": "https://example.com/api"}}
        svc = jar_svc()
        ctx = SimpleNamespace(state={"rollback": True}, service=svc, branch="main")
        steps = []

        async def fake_publish(_deploy_id, kind, payload):
            steps.append((payload.get("name"), payload.get("status")))

        with mock.patch("app.runner.httpx.request", return_value=resp(500, "")), \
                mock.patch("app.runner.events.publish", new=fake_publish), \
                mock.patch("app.runner.db.add_step", lambda *a, **k: None), \
                mock.patch.object(Runner, "_rollback_after_failure",
                                  new=mock.AsyncMock(
                                      side_effect=RuntimeError("探活失败；已回滚"))) as rb:
            with self.assertRaises(RuntimeError):
                asyncio.run(Runner()._h_http("d1", svc, stage, ctx, lambda *_: None,
                                             None, None))
        rb.assert_awaited_once()
        self.assertEqual(steps[0], ("healthcheck", "running"))
        self.assertEqual(steps[-1], ("healthcheck", "failed"))


class NotifyNodeCase(unittest.TestCase):
    def test_wanted_matrix(self):
        self.assertTrue(notify_wanted("always", "success"))
        self.assertTrue(notify_wanted("always", "failed"))
        self.assertTrue(notify_wanted("success", "success"))
        self.assertFalse(notify_wanted("success", "failed"))
        self.assertTrue(notify_wanted("failure", "failed"))
        self.assertTrue(notify_wanted("failure", "cancelled"))
        self.assertFalse(notify_wanted("failure", "success"))
        self.assertTrue(notify_wanted("", "success"))

    def test_handler_registers_deferred_node(self):
        ctx = SimpleNamespace(state={})
        stage = {"type": "notify.result", "params": {"on": "failure", "note": "夜间发布"}}
        lines = []
        asyncio.run(Runner()._h_notify("d1", jar_svc(), stage, ctx, lines.append, None, None))
        self.assertEqual(ctx.state["notify_nodes"], [{"on": "failure", "note": "夜间发布"}])
        self.assertTrue(any("仅失败" in line for line in lines))

    def test_enum_validated(self):
        problems = pipeline.validate_stages([
            {"type": "source.checkout"},
            {"type": "deploy.jar", "params": {"runtime": "none", "artifact": "a.jar"}},
            {"type": "notify.result", "params": {"on": "sometimes"}},
        ], "jar")
        self.assertTrue(any("只能是" in p["message"] for p in problems
                            if p["level"] == "error"))

    def test_notify_after_deploy_ok(self):
        problems = pipeline.validate_stages([
            {"type": "source.checkout"},
            {"type": "deploy.jar", "params": {"runtime": "none", "artifact": "a.jar"}},
            {"type": "check.health", "params": {"url": "http://127.0.0.1/h"}},
            {"type": "notify.result", "params": {"on": "always"}},
            {"type": "housekeeping.rotate", "params": {"keep_count": "3"}},
        ], "jar")
        self.assertFalse([p for p in problems if p["level"] == "error"], problems)

    def test_catalog_no_placeholder_left(self):
        self.assertEqual(pipeline.P1_NODES, ())
        for node_type in ("build.gradle", "check.http", "notify.result"):
            self.assertIn(node_type, pipeline.NODE_CATALOG)
            self.assertIn(node_type, runner_mod.STAGE_HANDLERS)

    def test_dispatches_in_order(self):
        calls = []
        svc = jar_svc(stages=[
            {"type": "source.checkout"},
            {"type": "build.gradle", "params": {"tasks": "bootJar"}},
            {"type": "deploy.jar", "params": {"runtime": "none", "artifact": "a.jar"}},
            {"type": "check.http", "params": {"url": "https://example.com/api"}},
            {"type": "notify.result", "params": {"on": "always"}},
        ])
        ctx = SimpleNamespace(branch="main", service=svc, state={}, version_dir=Path("v1"),
                              repo_dir=Path("."))

        async def fake_stage(_self, deploy_id, name, log, fn):
            calls.append(name)

        async def fake_deploy(_self, *a, **k):
            calls.append("deploy")

        async def fake_http(_self, *a, **k):
            calls.append("http")

        async def fake_notify(_self, *a, **k):
            calls.append("notify")

        async def fake_publish(*a, **k):
            return None

        with mock.patch.object(Runner, "_stage", fake_stage), \
                mock.patch.object(Runner, "_deploy_stage", fake_deploy), \
                mock.patch.object(Runner, "_h_http", fake_http), \
                mock.patch.object(Runner, "_h_notify", fake_notify), \
                mock.patch.object(Runner, "_checkout", lambda *a, **k: None), \
                mock.patch.object(Runner, "_commit", staticmethod(lambda repo: "c0ffee")), \
                mock.patch("app.runner.db.last_success_commit", return_value=None), \
                mock.patch("app.runner.events.publish", new=fake_publish), \
                mock.patch("app.runner.db.set_artifact", create=True):
            asyncio.run(Runner()._run_deploy("d3", svc, ctx, lambda *_: None,
                                             lambda *a, **k: 0, None))
        self.assertEqual(calls, ["checkout", "build", "deploy", "http", "notify"])


if __name__ == "__main__":
    unittest.main()
