"""历史查询的筛选/时间范围测试：since/until 是闭区间，和 status、q 可叠加。

跑法：python -m unittest tests.test_history -v
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import db  # noqa: E402


class HistoryFilterCase(unittest.TestCase):
    def setUp(self):
        self._orig = db._db_path
        self.tmp = Path(tempfile.mkdtemp(prefix="dh-hist-"))
        db._db_path = self.tmp / "deploys.db"
        db.init_db()
        # 三条记录分别落在 1 月、今天 00:00、今天正午前后
        self._mk("aaa111bbb222", "demo", "2026-01-05T10:00:00", "success", "abc111")
        self._mk("ccc333ddd444", "demo", "2026-12-13T00:00:01", "failed", "abc222")
        self._mk("eee555fff666", "other", "2026-12-13T12:00:00", "success", "def333")

    def tearDown(self):
        db._db_path = self._orig

    def _mk(self, did, svc, started, status, commit):
        db.create_deploy(did, svc, "手动触发", "main", status="running")
        with db._lock, db._conn() as c:
            c.execute('UPDATE deploys SET started_at=?, status=?, "commit"=? WHERE id=?',
                      (started, status, commit, did))

    def test_since_filters_out_old(self):
        rows = db.list_deploys(since="2026-12-13T00:00:00")
        ids = {r["id"] for r in rows}
        self.assertEqual(ids, {"ccc333ddd444", "eee555fff666"})

    def test_since_until_is_closed_interval(self):
        rows = db.list_deploys(since="2026-12-13T00:00:01", until="2026-12-13T12:00:00")
        ids = {r["id"] for r in rows}
        self.assertEqual(ids, {"ccc333ddd444", "eee555fff666"})

    def test_combines_with_status_and_service(self):
        rows = db.list_deploys(service="demo", status="failed", since="2026-12-13T00:00:00")
        self.assertEqual([r["id"] for r in rows], ["ccc333ddd444"])

    def test_no_range_returns_all(self):
        self.assertEqual(len(db.list_deploys()), 3)

    def test_keyword_search_covers_commit_and_service(self):
        """commit 是 SQL 关键字，拼 SQL 时必须加引号，否则整条查询 500。"""
        self.assertEqual([r["id"] for r in db.list_deploys(q="abc111")], ["aaa111bbb222"])
        self.assertEqual(len(db.list_deploys(q="other")), 1)
        self.assertEqual(db.list_deploys(q="查不到的zzz"), [])

    def test_offset_boundary_normalized_to_utc(self):
        """库里存 UTC 带 +00:00，前端传东八区偏移，边界必须按同一时刻比较。"""
        self._mk("ggg777hhh888", "demo", "2026-12-12T15:59:59+00:00", "success", "abc444")
        rows = db.list_deploys(since="2026-12-13T00:00:00+08:00")
        ids = {r["id"] for r in rows}
        self.assertIn("ccc333ddd444", ids)      # 2026-12-13T00:00:01 UTC，晚于边界
        self.assertNotIn("ggg777hhh888", ids)   # 差 1 秒，落在边界前


if __name__ == "__main__":
    unittest.main()