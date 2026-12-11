"""发布流程工具函数的回归测试（不依赖运行中的服务）。

跑法：  python -m unittest tests.test_deploy_ops -v
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import cleanup  # noqa: E402
from app.deployers import _atomic_copy, rollback  # noqa: E402


class BakRotationTest(unittest.TestCase):
    def test_keeps_latest_n_and_removes_rest(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            for i in range(5):
                p = d / f"app.jar.bak.{1000 + i}"
                p.write_text(f"old{i}")
                # 让 mtime 有明确先后
                os.utime(p, (time.time() - (5 - i) * 60, time.time() - (5 - i) * 60))

            lines: list[str] = []
            removed = cleanup.prune_bak_files(d, 2, lines.append)

            left = sorted(p.name for p in d.glob("app.jar.bak.*"))
            self.assertEqual(removed, 3)
            self.assertEqual(left, ["app.jar.bak.1003", "app.jar.bak.1004"])

    def test_keep_lower_than_one_still_keeps_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            (d / "app.jar.bak.1").write_text("x")
            self.assertEqual(cleanup.prune_bak_files(d, 0, lambda _: None), 0)
            self.assertEqual(len(list(d.glob("app.jar.bak.*"))), 1)

    def test_legacy_naming_is_also_rotated(self):
        """历史上的 app.jar.bak-<时间戳> 与 app.jar.prev 也要参与轮转。"""
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            now = time.time()
            files = ["app.jar.bak.100", "app.jar.bak-202612112354", "app.jar.prev"]
            for i, name in enumerate(files):
                p = d / name
                p.write_text(name)
                os.utime(p, (now - (3 - i) * 60, now - (3 - i) * 60))

            removed = cleanup.prune_bak_files(d, 1, lambda _: None)

            self.assertEqual(removed, 2)
            self.assertEqual([p.name for p in d.iterdir() if p.name != "app.jar"],
                             ["app.jar.prev"])


class AtomicCopyTest(unittest.TestCase):
    def test_replaces_content_and_leaves_no_temp(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            src = d / "staged.jar"
            dst = d / "app.jar"
            src.write_bytes(b"new-bytes")
            dst.write_bytes(b"old-bytes")

            _atomic_copy(src, dst)

            self.assertEqual(dst.read_bytes(), b"new-bytes")
            self.assertEqual([p.name for p in d.iterdir() if ".new-" in p.name], [])

    def test_creates_target_when_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            src = d / "staged.jar"
            src.write_bytes(b"x")
            dst = d / "app.jar"
            _atomic_copy(src, dst)
            self.assertTrue(dst.exists())


class LogPruneTest(unittest.TestCase):
    def test_old_logs_removed_but_min_keep_protected(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            old = d / "old.log"
            old.write_text("old")
            for i in range(3):
                (d / f"new{i}.log").write_text("new")
            # 全部伪装成 30 天前，但 min_keep=2 应保住最近两份
            past = time.time() - 30 * 86400
            for p in d.glob("*.log"):
                os.utime(p, (past, past))

            removed = cleanup.prune_logs(d, keep_days=14, min_keep=2, log=lambda _: None)
            self.assertEqual(removed, 2)
            self.assertEqual(len(list(d.glob("*.log"))), 2)

    def test_recent_logs_kept(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            (d / "a.log").write_text("a")
            self.assertEqual(cleanup.prune_logs(d, 14, 1, lambda _: None), 0)


class RollbackTest(unittest.TestCase):
    class _Ctx:
        def __init__(self, state: dict) -> None:
            self.service = {"healthcheck": {}}
            self.state = state
            self.calls: list[str] = []

        def log(self, line: str) -> None:
            pass

        def exec(self, cmd: str, cwd=None) -> int:
            self.calls.append(cmd)
            return 0

    def test_restores_backup_over_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            target, backup = d / "app.jar", d / "app.jar.bak.1"
            target.write_bytes(b"new-build")
            backup.write_bytes(b"last-good")
            ctx = self._Ctx({"rollback": {"backup": str(backup), "target": str(target),
                                          "service_name": ""}})

            ok, msg = rollback(ctx)

            self.assertTrue(ok, msg)
            self.assertEqual(target.read_bytes(), b"last-good")
            self.assertEqual(ctx.calls, [])  # 未配置 service_name 时不重启

    def test_restarts_service_and_reports(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            target, backup = d / "app.jar", d / "app.jar.bak.1"
            target.write_bytes(b"bad")
            backup.write_bytes(b"good")
            ctx = self._Ctx({"rollback": {"backup": str(backup), "target": str(target),
                                          "service_name": "faq-platform"}})

            ok, _ = rollback(ctx)

            self.assertTrue(ok)
            self.assertIn("systemctl restart faq-platform", ctx.calls)

    def test_no_backup_returns_failure(self):
        ctx = self._Ctx({"rollback": {"backup": "", "target": "", "service_name": ""}})
        ok, msg = rollback(ctx)
        self.assertFalse(ok)
        self.assertIn("没有可用的上一版备份", msg)


if __name__ == "__main__":
    unittest.main(verbosity=2)