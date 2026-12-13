"""重启清理测试：进程被 kill 后残留的进行中任务必须收尾成失败。

跑法：python -m unittest tests.test_recover -v
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import db  # noqa: E402


class RecoverCase(unittest.TestCase):
    def setUp(self):
        self._orig = db._db_path
        self.tmp = Path(tempfile.mkdtemp(prefix="dh-db-"))
        db._db_path = self.tmp / "deploys.db"
        db.init_db()

    def tearDown(self):
        db._db_path = self._orig

    def test_running_rows_become_failed(self):
        db.create_deploy("aaa111bbb222", "demo", "手动触发", "main", status="running")
        db.create_deploy("ccc333ddd444", "demo", "手动触发", "main", status="queued")
        db.add_step("aaa111bbb222", "build", "running", db.now_iso(), None, "")
        n = db.recover_interrupted()
        self.assertEqual(n, 2)
        for did in ("aaa111bbb222", "ccc333ddd444"):
            row = db.get_deploy(did)
            self.assertEqual(row["status"], "failed")
            self.assertIn("重启", row["error"] or "")
        steps = db.get_deploy("aaa111bbb222")["steps"]
        self.assertEqual(steps[0]["status"], "failed")

    def test_success_untouched(self):
        db.create_deploy("eee555fff666", "demo", "手动触发", "main", status="running")
        db.finish_deploy("eee555fff666", "success", "abc123", 1000, None)
        self.assertEqual(db.recover_interrupted(), 0)
        self.assertEqual(db.get_deploy("eee555fff666")["status"], "success")