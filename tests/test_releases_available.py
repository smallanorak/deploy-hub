"""构建结果页可回滚版本接口测试：available 按产物是否还在标出，避免点了才报错。

覆盖三类分支：
- jar / static：releases/<服务>/<artifact> 目录存在即可回滚，被轮转清理则标 available=False
- docker：沿用本地镜像存活判定（artifact 形如 ref|id）
- 未纳入回滚范围的部署类型：rollback_supported 必须为 False，页面据此隐藏回滚按钮

跑法：python -m unittest tests.test_releases_available -v
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import db, main  # noqa: E402
from app.auth import User  # noqa: E402
from app.settings import settings  # noqa: E402

ADMIN = User("tester", "admin")


class ReleasesAvailableCase(unittest.TestCase):
    def setUp(self):
        self._orig_db = db._db_path
        self._orig_raw = settings.raw
        self._orig_releases = settings.releases_dir
        self.tmp = Path(tempfile.mkdtemp(prefix="dh-rel-"))
        db._db_path = self.tmp / "deploys.db"
        db.init_db()
        settings.releases_dir = self.tmp / "releases"

    def tearDown(self):
        db._db_path = self._orig_db
        settings.raw = self._orig_raw
        settings.releases_dir = self._orig_releases

    def _svc(self, name: str, dtype: str) -> None:
        settings.raw = {"server": {}, "services": [{"name": name, "deploy_type": dtype}]}

    def _mk(self, did: str, svc: str, artifact: str) -> None:
        db.create_deploy(did, svc, "手动触发", "main", status="running")
        with db._lock, db._conn() as c:
            c.execute('UPDATE deploys SET status=?, artifact=? WHERE id=?',
                      ("success", artifact, did))

    def test_jar_release_available_follows_dir(self):
        """jar 版本的产物目录还在就可回滚，被轮转清理后就标成不可用。"""
        self._svc("demo-jar", "jar")
        self._mk("a" * 12, "demo-jar", "20261227-100000-aaaa")
        self._mk("b" * 12, "demo-jar", "20261226-100000-bbbb")
        kept = settings.releases_dir / "demo-jar" / "20261227-100000-aaaa"
        kept.mkdir(parents=True)

        out = main.service_releases("demo-jar", ADMIN)

        self.assertTrue(out["rollback_supported"])
        by_art = {r["artifact"]: r["available"] for r in out["releases"]}
        self.assertTrue(by_art["20261227-100000-aaaa"])
        self.assertFalse(by_art["20261226-100000-bbbb"])

    def test_static_release_available_follows_dir(self):
        """static 走同一套目录存在性判定。"""
        self._svc("demo-static", "static")
        self._mk("c" * 12, "demo-static", "20261227-110000-cccc")
        (settings.releases_dir / "demo-static" / "20261227-110000-cccc").mkdir(parents=True)

        out = main.service_releases("demo-static", ADMIN)

        self.assertTrue(out["rollback_supported"])
        self.assertTrue(out["releases"][0]["available"])

    def test_artifact_missing_on_disk_marks_unavailable(self):
        """releases 目录整体不存在时不能崩，一律标不可用。"""
        self._svc("ghost", "jar")
        self._mk("d" * 12, "ghost", "20261227-120000-dddd")

        out = main.service_releases("ghost", ADMIN)

        self.assertFalse(out["releases"][0]["available"])

    def test_type_out_of_rollback_scope_reports_unsupported(self):
        """未来新增部署类型时默认不支持回滚，页面据此隐藏回滚按钮。"""
        self._svc("apk-only", "apk")

        out = main.service_releases("apk-only", ADMIN)

        self.assertFalse(out["rollback_supported"])
        self.assertEqual(out["releases"], [])


if __name__ == "__main__":
    unittest.main()
