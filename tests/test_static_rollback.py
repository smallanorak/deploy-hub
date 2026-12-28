"""静态站部署后校验失败的回滚单测。"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import deployers  # noqa: E402


class RollbackStaticCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.web = self.root / "site"
        self.logs = []
        self.ctx = SimpleNamespace(service={"name": "demo", "static": {
            "web_root": str(self.web), "strategy": "copy"}},
            state={}, log=lambda line: self.logs.append(line),
            version_dir=self.root / "v1", repo_dir=self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def test_copy_strategy_restores_backup(self):
        self.web.mkdir()
        (self.web / "index.html").write_text("old", encoding="utf-8")
        (self.ctx.version_dir).mkdir()
        (self.ctx.version_dir / "index.html").write_text("new", encoding="utf-8")

        ok, msg = deployers.deploy_static(self.ctx)
        self.assertTrue(ok, msg)
        self.assertEqual((self.web / "index.html").read_text(encoding="utf-8"), "new")
        info = self.ctx.state["rollback"]
        self.assertEqual(info["strategy"], "copy")
        self.assertTrue(info["backup"])

        ok, msg = deployers.rollback_static_latest(self.ctx)
        self.assertTrue(ok, msg)
        self.assertEqual((self.web / "index.html").read_text(encoding="utf-8"), "old")
        self.assertIn("已回滚", msg)

    def test_first_release_without_backup_reports_clear_error(self):
        (self.ctx.version_dir).mkdir()
        (self.ctx.version_dir / "index.html").write_text("new", encoding="utf-8")
        ok, _ = deployers.deploy_static(self.ctx)
        self.assertTrue(ok)
        ok, msg = deployers.rollback_static_latest(self.ctx)
        self.assertFalse(ok)
        self.assertIn("没有上一版本", msg)

    def test_missing_state(self):
        ok, msg = deployers.rollback_static_latest(SimpleNamespace(state={}, log=lambda l: None))
        self.assertFalse(ok)
        self.assertIn("没有可用的回滚信息", msg)

    def test_registered_for_auto_rollback(self):
        self.assertIn("static", deployers.ROLLBACK)
        self.assertIs(deployers.ROLLBACK["static"], deployers.rollback_static_latest)


if __name__ == "__main__":
    unittest.main()
