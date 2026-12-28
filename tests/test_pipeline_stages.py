"""发布流水线节点化：节点目录、默认生成、顺序校验、旧字段同步、执行分派。

跑法：python -m unittest tests.test_pipeline_stages -v
"""
from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import pipeline  # noqa: E402
from app.runner import STAGE_HANDLERS, Runner  # noqa: E402
from app.service_store import ConfigError, validate  # noqa: E402


def jar_svc(**extra):
    svc = {
        "name": "demo-jar",
        "deploy_type": "jar",
        "git": {"url": "https://example.com/demo.git", "branch": "main"},
        "build": {"command": "mvn -B clean package -DskipTests", "artifact": "target/demo.jar"},
        "jar": {"runtime": "systemd", "service_name": "demo-jar"},
        "healthcheck": {"url": "http://127.0.0.1:8080/actuator/health", "expect_status": 200},
        "keep_count": 3,
    }
    svc.update(extra)
    return svc


def static_svc(**extra):
    svc = {
        "name": "demo-static",
        "deploy_type": "static",
        "git": {"url": "https://example.com/web.git", "branch": "main"},
        "build": {"command": "npm run build"},
        "static": {"source_dir": "dist", "web_root": "/var/www/demo", "strategy": "symlink"},
    }
    svc.update(extra)
    return svc


def docker_svc(**extra):
    svc = {
        "name": "demo-docker",
        "deploy_type": "docker",
        "git": {"url": "https://example.com/stack.git", "branch": "main"},
        "docker": {"up_command": "docker compose up -d --build"},
    }
    svc.update(extra)
    return svc


def types_of(stages):
    return [s["type"] for s in stages]


class CatalogCase(unittest.TestCase):
    def test_every_node_has_handler(self):
        missing = set(pipeline.NODE_CATALOG) - set(STAGE_HANDLERS)
        self.assertFalse(missing, f"节点没有执行器：{missing}")
        extra = set(STAGE_HANDLERS) - set(pipeline.NODE_CATALOG)
        self.assertFalse(extra, f"执行器没有对应节点：{extra}")

    def test_catalog_payload_has_params_meta(self):
        payload = {item["type"]: item for item in pipeline.catalog_payload()}
        self.assertIn("build.maven", payload)
        goals = next(p for p in payload["build.maven"]["params"] if p["key"] == "goals")
        self.assertTrue(goals["required"])
        self.assertEqual(goals["default"], "clean package -DskipTests")

    def test_defaults_reference_catalog(self):
        for dtype, stages in pipeline.DEFAULTS.items():
            self.assertIn(dtype, pipeline.DEPLOY_TYPES)
            for node_type in stages:
                self.assertIn(node_type, pipeline.NODE_CATALOG)

    def test_no_script_node_exists(self):
        for node_type in pipeline.NODE_CATALOG:
            self.assertFalse(node_type.startswith(("shell", "run.", "script")),
                             f"不允许任意脚本节点：{node_type}")


class DefaultStagesCase(unittest.TestCase):
    def test_jar_default_matches_legacy_chain(self):
        stages = pipeline.default_stages(jar_svc())
        self.assertEqual(types_of(stages), [
            "source.checkout", "check.preflight", "build.command", "deploy.jar",
            "check.health", "housekeeping.rotate",
        ])
        deploy = stages[3]["params"]
        self.assertEqual(deploy["runtime"], "systemd")
        self.assertEqual(deploy["service_name"], "demo-jar")
        self.assertEqual(deploy["artifact"], "target/demo.jar")

    def test_static_default_uses_command_node(self):
        stages = pipeline.default_stages(static_svc())
        self.assertIn("build.command", types_of(stages))
        deploy = next(s for s in stages if s["type"] == "deploy.static")["params"]
        self.assertEqual(deploy["web_root"], "/var/www/demo")
        self.assertEqual(deploy["strategy"], "symlink")

    def test_docker_default(self):
        stages = pipeline.default_stages(docker_svc())
        self.assertEqual(types_of(stages), [
            "source.checkout", "check.preflight", "deploy.docker",
            "housekeeping.rotate",
        ])

    def test_skip_build_and_no_health(self):
        stages = pipeline.default_stages(jar_svc(build={"skip": True, "artifact": "app.jar"},
                                                 healthcheck={}))
        self.assertIn("build.skip", types_of(stages))
        self.assertNotIn("check.health", types_of(stages))

    def test_expect_status_list_takes_first(self):
        svc = jar_svc(healthcheck={"url": "http://127.0.0.1:1/h", "expect_status": [204, 200]})
        stage = next(s for s in pipeline.default_stages(svc) if s["type"] == "check.health")
        self.assertEqual(stage["params"]["expect_status"], "204")
        self.assertEqual(pipeline.validate_stages(pipeline.default_stages(svc), "jar"), [])

    def test_maven_default_when_no_command(self):
        svc = jar_svc(build={"artifact": "target/demo.jar"})
        self.assertIn("build.maven", types_of(pipeline.default_stages(svc)))


class NormalizeCase(unittest.TestCase):
    def test_explicit_stages_win_and_params_filled(self):
        svc = jar_svc(stages=[
            {"type": "source.checkout"},
            {"type": "deploy.jar", "params": {"runtime": "nohup", "artifact": "a.jar"}},
        ])
        stages = pipeline.normalize_stages(svc)
        self.assertEqual(types_of(stages), ["source.checkout", "deploy.jar"])
        self.assertEqual(stages[1]["params"]["runtime"], "nohup")
        self.assertEqual(stages[1]["params"]["service_name"], "")

    def test_unknown_type_raises(self):
        with self.assertRaises(pipeline.PipelineError):
            pipeline.normalize_stages(jar_svc(stages=[{"type": "shell.run"}]))

    def test_deploy_type_of(self):
        self.assertEqual(pipeline.deploy_type_of([{"type": "deploy.static", "params": {}}]), "static")
        self.assertIsNone(pipeline.deploy_type_of([{"type": "source.checkout", "params": {}}]))


class ValidateCase(unittest.TestCase):
    def errors(self, stages, dtype="jar"):
        return [p["message"] for p in pipeline.validate_stages(stages, dtype)
                if p["level"] == "error"]

    def test_default_is_valid(self):
        self.assertEqual(self.errors(pipeline.default_stages(jar_svc())), [])

    def test_first_must_be_checkout(self):
        msgs = self.errors([
            {"type": "check.preflight"},
            {"type": "deploy.jar", "params": {"runtime": "none", "artifact": "a.jar"}},
        ])
        self.assertTrue(any("第 1 个节点必须是" in m for m in msgs), msgs)

    def test_two_deploys_rejected(self):
        msgs = self.errors([
            {"type": "source.checkout"},
            {"type": "deploy.jar", "params": {"runtime": "none", "artifact": "a.jar"}},
            {"type": "deploy.jar", "params": {"runtime": "none", "artifact": "b.jar"}},
        ])
        self.assertTrue(any("部署节点" in m for m in msgs), msgs)

    def test_deploy_type_mismatch(self):
        msgs = self.errors([
            {"type": "source.checkout"},
            {"type": "deploy.static",
             "params": {"source_dir": "dist", "web_root": "/var/www/x"}},
        ], "jar")
        self.assertTrue(any("不一致" in m for m in msgs), msgs)

    def test_unknown_type_and_param(self):
        msgs = self.errors([
            {"type": "source.checkout"},
            {"type": "deploy.jar",
             "params": {"runtime": "none", "artifact": "a.jar", "artifcat": "typo"}},
        ])
        self.assertTrue(any("没有参数" in m for m in msgs), msgs)
        msgs = self.errors([{"type": "source.checkout"}, {"type": "deploy.jar"},
                            {"type": "notify.result"}])
        self.assertTrue(any("未知" in m for m in msgs), msgs)

    def test_required_and_ranges(self):
        msgs = self.errors([
            {"type": "source.checkout"},
            {"type": "deploy.jar", "params": {"runtime": "systemd"}},
        ])
        self.assertTrue(any("unit / 进程名" in m for m in msgs), msgs)
        self.assertTrue(any("产物路径" in m for m in msgs), msgs)

        msgs = self.errors([
            {"type": "source.checkout"},
            {"type": "deploy.jar", "params": {"runtime": "none", "artifact": "a.jar"}},
            {"type": "housekeeping.rotate", "params": {"keep_count": "0"}},
        ])
        self.assertTrue(any("不能小于 1" in m for m in msgs), msgs)

    def test_enum_and_pattern(self):
        msgs = self.errors([
            {"type": "source.checkout"},
            {"type": "deploy.jar", "params": {"runtime": "tmux", "artifact": "a.jar"}},
        ])
        self.assertTrue(any("只能是" in m for m in msgs), msgs)
        msgs = self.errors([
            {"type": "source.checkout"},
            {"type": "deploy.jar", "params": {"runtime": "none", "artifact": "a.jar"}},
            {"type": "check.health", "params": {"url": "127.0.0.1:8080/health"}},
        ])
        self.assertTrue(any("格式不对" in m for m in msgs), msgs)

    def test_path_traversal_rejected(self):
        for bad in ("/opt/app.jar", "../secret.jar", "C:\\temp\\a.jar"):
            msgs = self.errors([
                {"type": "source.checkout"},
                {"type": "deploy.jar", "params": {"runtime": "none", "artifact": bad}},
            ])
            self.assertTrue(any("相对路径" in m for m in msgs), (bad, msgs))

    def test_duplicate_nonrepeatable(self):
        msgs = self.errors([
            {"type": "source.checkout"},
            {"type": "check.preflight"},
            {"type": "check.preflight"},
            {"type": "deploy.jar", "params": {"runtime": "none", "artifact": "a.jar"}},
        ])
        self.assertTrue(any("重复出现" in m for m in msgs), msgs)

    def test_build_after_deploy_and_health_before(self):
        msgs = self.errors([
            {"type": "source.checkout"},
            {"type": "deploy.jar", "params": {"runtime": "none", "artifact": "a.jar"}},
            {"type": "build.maven"},
            {"type": "check.health", "params": {"url": "http://127.0.0.1/h"}},
        ])
        self.assertTrue(any("必须在部署节点之前" in m for m in msgs), msgs)
        msgs = self.errors([
            {"type": "source.checkout"},
            {"type": "check.health", "params": {"url": "http://127.0.0.1/h"}},
            {"type": "deploy.jar", "params": {"runtime": "none", "artifact": "a.jar"}},
        ])
        self.assertTrue(any("必须在部署节点之后" in m for m in msgs), msgs)

    def test_last_zone_must_be_last(self):
        msgs = self.errors([
            {"type": "housekeeping.rotate", "params": {"keep_count": "5"}},
            {"type": "source.checkout"},
            {"type": "deploy.jar", "params": {"runtime": "none", "artifact": "a.jar"}},
        ])
        self.assertTrue(any("只能放在最后" in m for m in msgs), msgs)

    def test_missing_health_is_warning_only(self):
        problems = pipeline.validate_stages([
            {"type": "source.checkout"},
            {"type": "deploy.jar", "params": {"runtime": "none", "artifact": "a.jar"}},
            {"type": "housekeeping.rotate", "params": {"keep_count": "5"}},
        ], "jar")
        self.assertFalse([p for p in problems if p["level"] == "error"])
        self.assertTrue(any(p["level"] == "warn" for p in problems))


class ServiceStoreCase(unittest.TestCase):
    def test_save_derives_deploy_type_and_syncs_legacy(self):
        svc = {
            "name": "demo-new",
            "git": {"url": "https://example.com/x.git", "branch": "main"},
            "stages": [
                {"type": "source.checkout"},
                {"type": "build.maven", "params": {"goals": "clean package -DskipTests"}},
                {"type": "deploy.jar",
                 "params": {"runtime": "systemd", "service_name": "demo-new",
                            "artifact": "target/demo.jar"}},
                {"type": "check.health", "params": {"url": "http://127.0.0.1:9090/actuator/health"}},
                {"type": "housekeeping.rotate", "params": {"keep_count": "2"}},
            ],
        }
        out = validate(dict(svc))
        self.assertEqual(out["deploy_type"], "jar")
        self.assertEqual(out["build"]["command"], "mvn -B clean package -DskipTests")
        self.assertEqual(out["build"]["artifact"], "target/demo.jar")
        self.assertEqual(out["jar"]["service_name"], "demo-new")
        self.assertEqual(out["healthcheck"]["url"], "http://127.0.0.1:9090/actuator/health")
        self.assertEqual(out["keep_count"], 2)

    def test_legacy_save_gets_explicit_stages(self):
        out = validate(jar_svc())
        self.assertEqual(types_of(out["stages"]), [
            "source.checkout", "check.preflight", "build.command", "deploy.jar",
            "check.health", "housekeeping.rotate",
        ])

    def test_bad_stages_rejected_with_index(self):
        with self.assertRaises(ConfigError) as ctx:
            validate(jar_svc(stages=[
                {"type": "source.checkout"},
                {"type": "deploy.jar", "params": {}},
            ]))
        self.assertIn("第 2 个节点", str(ctx.exception))

    def test_archived_service_skips_stage_sync(self):
        out = validate({
            "name": "demo-old", "deploy_type": "static", "archived": True,
            "static": {"source_dir": "dist", "web_root": ""},
        })
        self.assertNotIn("stages", out)


class DispatchCase(unittest.TestCase):
    """执行顺序：节点序列必须按顺序落到既有原子动作上。"""

    def run_pipeline(self, svc):
        calls = []
        runner = Runner()
        ctx = SimpleNamespace(branch="main", repo_dir=Path("."), service=svc,
                              version_dir=Path("v1"), state={}, env={})

        async def fake_stage(_self, deploy_id, name, log, fn):
            calls.append(name)
            await asyncio.to_thread(fn)

        async def fake_preflight(_self, *a, **k):
            calls.append("preflight")

        async def fake_deploy(_self, *a, **k):
            calls.append("deploy")

        async def fake_health(_self, *a, **k):
            calls.append("healthcheck")

        with mock.patch.object(Runner, "_stage", fake_stage), \
                mock.patch.object(Runner, "_preflight", fake_preflight), \
                mock.patch.object(Runner, "_deploy_stage", fake_deploy), \
                mock.patch.object(Runner, "_health_stage", fake_health), \
                mock.patch.object(Runner, "_checkout", lambda *a, **k: calls.append("checkout-io")), \
                mock.patch.object(Runner, "_build", lambda *a, **k: calls.append("build-io")), \
                mock.patch.object(Runner, "_commit", staticmethod(lambda repo: "abc123")), \
                mock.patch("app.runner.db.last_success_commit", return_value=None), \
                mock.patch("app.runner.events.publish", new=mock.AsyncMock()), \
                mock.patch("app.runner.db.set_artifact", create=True):
            commit = asyncio.run(runner._run_deploy("d1", svc, ctx, lambda *_: None,
                                                    lambda *a, **k: 0, None))
        return calls, commit, ctx

    def test_custom_order_is_respected(self):
        svc = jar_svc(stages=[
            {"type": "source.checkout"},
            {"type": "check.preflight"},
            {"type": "build.command", "params": {"command": "gradle bootJar"}},
            {"type": "deploy.jar",
             "params": {"runtime": "nohup", "artifact": "build/app.jar"}},
            {"type": "check.health", "params": {"url": "http://127.0.0.1:1/h"}},
            {"type": "housekeeping.rotate", "params": {"keep_count": "4"}},
        ])
        calls, commit, ctx = self.run_pipeline(svc)
        self.assertEqual(calls, ["checkout", "checkout-io", "preflight",
                                 "build", "build-io", "deploy", "healthcheck"])
        self.assertEqual(commit, "abc123")
        self.assertEqual(ctx.state["keep_count"], 4)
        self.assertEqual(ctx.service["build"]["artifact"], "build/app.jar")

    def test_skip_build_logs_not_run(self):
        svc = jar_svc(stages=[
            {"type": "source.checkout"},
            {"type": "build.skip"},
            {"type": "deploy.jar", "params": {"runtime": "none", "artifact": "a.jar"}},
        ])
        lines = []
        calls = []
        runner = Runner()
        ctx = SimpleNamespace(branch="main", repo_dir=Path("."), service=svc,
                              version_dir=Path("v1"), state={}, env={})

        async def fake_stage(_self, deploy_id, name, log, fn):
            calls.append(name)

        async def fake_deploy(_self, *a, **k):
            calls.append("deploy")

        with mock.patch.object(Runner, "_stage", fake_stage), \
                mock.patch.object(Runner, "_deploy_stage", fake_deploy), \
                mock.patch.object(Runner, "_checkout", lambda *a, **k: None), \
                mock.patch.object(Runner, "_commit", staticmethod(lambda repo: "c0ffee")), \
                mock.patch("app.runner.db.last_success_commit", return_value=None), \
                mock.patch("app.runner.events.publish", new=mock.AsyncMock()), \
                mock.patch("app.runner.db.set_artifact", create=True):
            asyncio.run(runner._run_deploy("d2", svc, ctx, lines.append,
                                           lambda *a, **k: 0, None))
        self.assertNotIn("build", calls)
        self.assertTrue(any("跳过" in line for line in lines if line), lines)


if __name__ == "__main__":
    unittest.main()
