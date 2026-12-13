"""探活与日志增量：/healthz 字段、磁盘/内存提示、/log?offset= 切片。

跑法：python -m unittest tests.test_healthz -v
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import guard, main  # noqa: E402
from app.settings import settings  # noqa: E402


class HealthCase(unittest.TestCase):
    def test_healthz_ok(self):
        body = main.healthz()
        import json
        data = json.loads(body.body)
        self.assertEqual(data["status"], "ok")
        self.assertTrue(data["db_ok"])
        for key in ("version", "uptime_sec", "running", "queue_len",
                    "max_parallel", "disk_free_gb", "mem_used_mb", "disk_level"):
            self.assertIn(key, data)
        self.assertEqual(body.status_code, 200)

    def test_healthz_db_down(self):
        with mock.patch.object(main.db, "ping", side_effect=RuntimeError("disk I/O error")):
            resp = main.healthz()
        import json
        data = json.loads(resp.body)
        self.assertEqual(resp.status_code, 503)
        self.assertFalse(data["db_ok"])
        self.assertIn("disk I/O error", data["db_error"])

    def test_warnings_empty_when_healthy(self):
        with mock.patch.object(guard, "disk_free_gb", return_value=100.0), \
             mock.patch.object(guard, "memory_snapshot",
                               return_value={"used_mb": 100, "max_mb": 1000, "percent": 10.0}):
            self.assertEqual(main._runtime_warnings(), [])

    def test_warnings_disk_low(self):
        with mock.patch.object(guard, "disk_free_gb", return_value=1.0), \
             mock.patch.object(guard, "memory_snapshot",
                               return_value={"used_mb": 1, "max_mb": 1000, "percent": 1.0}):
            warns = main._runtime_warnings()
        self.assertEqual(len(warns), 1)
        self.assertEqual(warns[0]["level"], "warn")
        self.assertIn("磁盘", warns[0]["text"])

    def test_warnings_disk_blocked(self):
        with mock.patch.object(guard, "disk_free_gb", return_value=0.1), \
             mock.patch.object(guard, "memory_snapshot",
                               return_value={"used_mb": 1, "max_mb": 1000, "percent": 1.0}):
            warns = main._runtime_warnings()
        self.assertEqual(warns[0]["level"], "error")
        self.assertIn("停止接受", warns[0]["text"])

    def test_warnings_memory_high(self):
        with mock.patch.object(guard, "disk_free_gb", return_value=100.0), \
             mock.patch.object(guard, "memory_snapshot",
                               return_value={"used_mb": 900, "max_mb": 1000, "percent": 90.0}):
            warns = main._runtime_warnings()
        self.assertEqual(len(warns), 1)
        self.assertIn("内存", warns[0]["text"])

    def test_disk_headroom_blocks_deploy(self):
        with mock.patch.object(guard, "disk_free_gb", return_value=0.1):
            with self.assertRaises(main.HTTPException) as ctx:
                main._ensure_disk_headroom()
        self.assertEqual(ctx.exception.status_code, 507)


class LogOffsetCase(unittest.TestCase):
    def test_slices_from_offset(self):
        self.assertEqual(main._slice_log_lines(["a", "b", "c"], 2), (["c"], 2))

    def test_offset_zero_returns_all(self):
        self.assertEqual(main._slice_log_lines(["a"], 0), (["a"], 0))

    def test_offset_beyond_total_clamped(self):
        self.assertEqual(main._slice_log_lines(["a", "b"], 9), ([], 2))

    def test_negative_offset(self):
        self.assertEqual(main._slice_log_lines(["a"], -5), (["a"], 0))


if __name__ == "__main__":
    unittest.main()