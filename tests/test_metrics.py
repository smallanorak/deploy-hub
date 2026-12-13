"""指标：窗口内成功率与 P50/P95 耗时。

跑法：python -m unittest tests.test_metrics -v
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import db  # noqa: E402


class MetricsCase(unittest.TestCase):
    def setUp(self):
        self._orig = db._db_path
        self.tmp = Path(tempfile.mkdtemp(prefix="dh-metrics-"))
        db._db_path = self.tmp / "deploys.db"
        db.init_db()
        self._mk("m1", "svc-a", "2026-12-12T10:00:00", "success", 1000)
        self._mk("m2", "svc-a", "2026-12-12T11:00:00", "success", 2000)
        self._mk("m3", "svc-a", "2026-12-12T12:00:00", "success", 3000)
        self._mk("m4", "svc-a", "2026-12-12T13:00:00", "failed", 500)
        self._mk("m5", "svc-b", "2026-12-12T14:00:00", "success", 5000)
        # 窗口外的老记录不该被算进来
        self._mk("m6", "svc-a", "2026-01-01T10:00:00", "failed", 9999)
        # 排队中的没有耗时，不参与统计
        self._mk("m7", "svc-c", "2026-12-12T15:00:00", "queued", None)

    def tearDown(self):
        db._db_path = self._orig

    def _mk(self, did, svc, started, status, duration):
        db.create_deploy(did, svc, "手动触发", "main", status="running")
        with db._lock, db._conn() as c:
            c.execute("UPDATE deploys SET started_at=?, status=?, duration_ms=? WHERE id=?",
                      (started, status, duration, did))

    def test_scope_and_rate(self):
        data = db.metrics_since("2026-12-12T00:00:00")
        self.assertEqual(data["total"], 5)
        self.assertEqual(data["success"], 4)
        self.assertEqual(data["failed"], 1)
        self.assertEqual(data["success_rate"], 80.0)
        self.assertEqual(data["services"]["svc-a"]["total"], 4)
        self.assertEqual(data["services"]["svc-a"]["failed"], 1)
        self.assertNotIn("svc-c", data["services"])

    def test_percentiles(self):
        data = db.metrics_since("2026-12-12T00:00:00")
        a = data["services"]["svc-a"]
        # 成功耗时 1000/2000/3000：中位数 2000，P95 落在最大值
        self.assertEqual(a["p50_ms"], 2000)
        self.assertEqual(a["p95_ms"], 3000)
        self.assertEqual(data["services"]["svc-b"]["p50_ms"], 5000)

    def test_empty_window(self):
        data = db.metrics_since("2030-01-01T00:00:00")
        self.assertEqual(data["total"], 0)
        self.assertIsNone(data["success_rate"])
        self.assertEqual(data["p95_ms"], 0)
        self.assertEqual(data["services"], {})

    def test_percentile_helper(self):
        self.assertEqual(db._percentile([], 0.5), 0)
        self.assertEqual(db._percentile([7], 0.95), 7)
        self.assertEqual(db._percentile([1, 2, 3, 4], 0.5), 3)


if __name__ == "__main__":
    unittest.main()