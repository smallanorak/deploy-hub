"""队列与手动回滚的回归测试（不连真实发布环境）。

跑法：python -m unittest tests.test_queue_rollback -v
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import deployers  # noqa: E402
from app.runner import QueueFullError, Runner  # noqa: E402
from app.settings import settings  # noqa: E402

SVC = {"name": "demo", "deploy_type": "jar", "enabled": True,
       "git": {"branch": "main"},
       "jar": {"install_dir": "/tmp/demo", "service_name": "demo"}}


class QueueTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = MagicMock()
        self.patcher = patch("app.runner.db", self.db)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)
        self.runner = Runner()
        self.runner.start = lambda: None          # 不真的起 worker
        self.addCleanup(patch.stopall)

    async def test_enqueue_and_position(self):
        r1 = await self.runner.trigger(SVC, "手动触发", actor="cxb")
        r2 = await self.runner.trigger(SVC, "手动触发", actor="cxb")
        self.assertFalse(r1["duplicate"])
        self.assertEqual(r1["position"], 1)
        self.assertEqual(r2["position"], 2)
        self.assertEqual(self.runner.queue_len, 2)
        # 入队时落库就是 queued，而不是 running
        self.assertEqual(self.db.create_deploy.call_args_list[0].kwargs["status"], "queued")
        self.assertEqual(self.db.create_deploy.call_args_list[0].kwargs["actor"], "cxb")

    async def test_same_commit_deduped(self):
        r1 = await self.runner.trigger(SVC, "自动发布", commit="abc1234")
        r2 = await self.runner.trigger(SVC, "自动发布", commit="abc1234")
        self.assertEqual(r1["deploy_id"], r2["deploy_id"])
        self.assertTrue(r2["duplicate"])
        self.assertEqual(self.runner.queue_len, 1)

    async def test_queue_full_raises(self):
        with patch.object(settings, "queue_max", 1):
            await self.runner.trigger(SVC, "手动触发")
            with self.assertRaises(QueueFullError):
                await self.runner.trigger(SVC, "手动触发")

    async def test_cancel_queued_item(self):
        res = await self.runner.trigger(SVC, "手动触发")
        self.assertTrue(self.runner.cancel(res["deploy_id"]))
        self.assertEqual(self.runner.queue_len, 0)
        self.db.finish_deploy.assert_called_once()
        self.assertEqual(self.db.finish_deploy.call_args.args[1], "cancelled")

    async def test_cancel_unknown_returns_false(self):
        self.assertFalse(self.runner.cancel("nope"))

    def test_snapshot_shape(self):
        self.assertEqual(self.runner.snapshot(), [])


class FakeCtx:
    def __init__(self, service: dict, state: dict | None = None):
        self.service = service
        self.state = state or {}
        self.version_dir = Path(".")
        self.repo_dir = Path(".")
        self.env = {}
        self.cmds: list[str] = []
        self.logs: list[str] = []

    def log(self, msg: str) -> None:
        self.logs.append(msg)

    def exec(self, cmd: str, cwd=None) -> int:
        self.cmds.append(cmd)
        return 0


class JarRollbackTest(unittest.TestCase):
    def test_restore_jar_and_keep_previous(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            release = root / "releases" / "demo" / "20261201-010101"
            release.mkdir(parents=True)
            (release / "app.jar").write_text("OLD")
            install = root / "install"
            install.mkdir()
            (install / "app.jar").write_text("NEW")

            svc = {**SVC, "jar": {"install_dir": str(install), "service_name": "demo"}}
            ctx = FakeCtx(svc, {"rollback_target": {"release_dir": str(release)}})
            with patch.object(deployers, "wait_health", return_value=(True, "ok")):
                ok, msg = deployers._rollback_jar_release(ctx, ctx.state["rollback_target"])

            self.assertTrue(ok, msg)
            self.assertEqual((install / "app.jar").read_text(), "OLD")
            backups = list(install.glob("app.jar.pre-rollback.*"))
            self.assertEqual(len(backups), 1)
            self.assertEqual(backups[0].read_text(), "NEW")
            self.assertTrue(any("systemctl restart demo" in c for c in ctx.cmds))

    def test_missing_release_jar(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctx = FakeCtx(SVC, {"rollback_target": {"release_dir": tmp}})
            ok, msg = deployers._rollback_jar_release(ctx, ctx.state["rollback_target"])
            self.assertFalse(ok)
            self.assertIn("app.jar", msg)


class StaticRollbackTest(unittest.TestCase):
    def test_symlink_switches_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            release = root / "releases" / "demo" / "20261201-010101"
            release.mkdir(parents=True)
            (release / "index.html").write_text("v1")
            web_root = root / "web"
            svc = {"name": "demo", "deploy_type": "static",
                   "static": {"web_root": str(web_root), "strategy": "symlink"}}
            ctx = FakeCtx(svc, {"rollback_target": {"release_dir": str(release)}})
            try:
                with patch.object(deployers, "wait_health", return_value=(True, "ok")):
                    ok, msg = deployers._rollback_static_release(ctx, ctx.state["rollback_target"])
            except OSError as exc:
                self.skipTest(f"当前系统不允许创建符号链接：{exc}")
            self.assertTrue(ok, msg)
            self.assertTrue(web_root.is_symlink())
            self.assertEqual((web_root / "index.html").read_text(), "v1")

    def test_missing_release_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctx = FakeCtx({"name": "demo", "deploy_type": "static"},
                          {"rollback_target": {"release_dir": str(Path(tmp) / "nope")}})
            ok, msg = deployers._rollback_static_release(ctx, ctx.state["rollback_target"])
            self.assertFalse(ok)
            self.assertIn("不存在", msg)


class DockerRollbackTest(unittest.TestCase):
    def test_retag_and_up(self):
        svc = {"name": "demo", "deploy_type": "docker",
               "docker": {"up_command": "docker compose up -d"}}
        ctx = FakeCtx(svc, {"rollback_target": {"image": "demo/app:latest|sha256:abc"}})
        with patch.object(deployers, "wait_health", return_value=(True, "ok")):
            ok, msg = deployers._rollback_docker_release(ctx, ctx.state["rollback_target"])
        self.assertTrue(ok, msg)
        self.assertIn("docker tag sha256:abc demo/app:latest", ctx.cmds)
        self.assertIn("docker compose up -d", ctx.cmds)

    def test_missing_image_ref(self):
        ctx = FakeCtx({"name": "demo", "deploy_type": "docker"}, {"rollback_target": {}})
        ok, msg = deployers._rollback_docker_release(ctx, {})
        self.assertFalse(ok)
        self.assertIn("镜像引用", msg)


class DispatchTest(unittest.TestCase):
    def test_unsupported_type(self):
        ctx = FakeCtx({"name": "demo", "deploy_type": "ftp"}, {})
        ok, msg = deployers.rollback_to_release(ctx)
        self.assertFalse(ok)
        self.assertIn("不支持", msg)


if __name__ == "__main__":
    unittest.main()