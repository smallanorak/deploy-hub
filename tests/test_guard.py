"""运行环境自检：磁盘分级、内存快照、单实例锁。

跑法：python -m unittest tests.test_guard -v
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import guard  # noqa: E402


class DiskCase(unittest.TestCase):
    def test_classify(self):
        self.assertEqual(guard.classify_disk(10.0, 2, 0.5), "ok")
        self.assertEqual(guard.classify_disk(1.2, 2, 0.5), "degraded")
        self.assertEqual(guard.classify_disk(0.4, 2, 0.5), "blocked")

    def test_unknown_disk_does_not_block(self):
        # 探测失败（返回 None）不能挡住发布，否则一个权限问题就把平台锁死
        self.assertEqual(guard.classify_disk(None, 2, 0.5), "ok")

    def test_free_gb_readable(self):
        free = guard.disk_free_gb(Path(tempfile.gettempdir()))
        self.assertIsInstance(free, float)
        self.assertGreater(free, 0)

    def test_free_gb_missing_path(self):
        self.assertIsNone(guard.disk_free_gb(Path("Q:/nope/not/here")))


class MemoryCase(unittest.TestCase):
    def test_snapshot_shape(self):
        snap = guard.memory_snapshot()
        self.assertEqual(set(snap), {"used_mb", "max_mb", "percent"})
        if snap["percent"] is not None:
            self.assertGreaterEqual(snap["percent"], 0)
            self.assertLessEqual(snap["percent"], 100)


class LockCase(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="dh-lock-"))
        self.path = self.dir / ".deploy-hub.lock"

    def test_acquire_and_release(self):
        ok, why = guard.acquire_instance_lock(self.path)
        self.assertTrue(ok, why)
        self.assertEqual(self.path.read_text().strip(), str(os.getpid()))
        guard.release_instance_lock(self.path)
        self.assertFalse(self.path.exists())

    def test_second_instance_refused(self):
        self.path.write_text("424242", encoding="utf-8")
        with mock.patch.object(guard, "pid_alive", return_value=True):
            ok, why = guard.acquire_instance_lock(self.path)
        self.assertFalse(ok)
        self.assertIn("424242", why)

    def test_stale_lock_is_taken_over(self):
        # 上次被 kill -9，pid 已不存在：新进程应该直接接管
        self.path.write_text("424242", encoding="utf-8")
        with mock.patch.object(guard, "pid_alive", return_value=False):
            ok, _ = guard.acquire_instance_lock(self.path)
        self.assertTrue(ok)
        self.assertEqual(self.path.read_text().strip(), str(os.getpid()))

    def test_release_keeps_other_pid_file(self):
        self.path.write_text("424242", encoding="utf-8")
        guard.release_instance_lock(self.path)
        self.assertTrue(self.path.exists())


if __name__ == "__main__":
    unittest.main()