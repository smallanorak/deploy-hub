"""同步状态与概览：卡片「落后 N 个提交」的数据来源。

跑法：python -m unittest tests.test_summary -v
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import main, preview, db  # noqa: E402
from app.settings import settings  # noqa: E402

SVC = {"name": "demo", "git": {"url": "https://example.com/a.git", "branch": "main"}}


class SyncStateCase(unittest.TestCase):
    def test_no_git(self):
        info = preview.sync_state({"name": "x"})
        self.assertEqual(info["state"], "na")

    def test_unknown_when_remote_unreadable(self):
        with mock.patch.object(preview, "remote_head", return_value=(None, "网络不通")):
            info = preview.sync_state(SVC)
        self.assertEqual(info["state"], "unknown")
        self.assertIn("网络不通", info["reason"])

    def test_first_when_no_success_record(self):
        with mock.patch.object(preview, "remote_head", return_value=("a" * 40, "")), \
             mock.patch.object(preview.db, "last_success_commit", return_value=None):
            info = preview.sync_state(SVC)
        self.assertEqual(info["state"], "first")

    def test_current_when_same_commit(self):
        sha = "b" * 40
        with mock.patch.object(preview, "remote_head", return_value=(sha, "")), \
             mock.patch.object(preview.db, "last_success_commit", return_value=sha):
            info = preview.sync_state(SVC)
        self.assertEqual(info["state"], "current")
        self.assertEqual(info["behind"], 0)

    def test_behind_count(self):
        with mock.patch.object(preview, "remote_head", return_value=("c" * 40, "")), \
             mock.patch.object(preview.db, "last_success_commit", return_value="d" * 40), \
             mock.patch.object(preview, "count_between", return_value=3):
            info = preview.sync_state(SVC)
        self.assertEqual(info["state"], "behind")
        self.assertEqual(info["behind"], 3)

    def test_behind_count_unknown_is_none(self):
        # 浅克隆算不出提交数时给 None，前端写「有新提交」而不是编个数字
        with mock.patch.object(preview, "remote_head", return_value=("c" * 40, "")), \
             mock.patch.object(preview.db, "last_success_commit", return_value="d" * 40), \
             mock.patch.object(preview, "count_between", return_value=None):
            info = preview.sync_state(SVC)
        self.assertEqual(info["state"], "behind")
        self.assertIsNone(info["behind"])


class SummaryEndpointCase(unittest.TestCase):
    def setUp(self):
        main._SYNC_CACHE.clear()

    def _svc(self, name, url="https://example.com/a.git"):
        return {"name": name, "git": {"url": url, "branch": "main"}}

    def test_counts(self):
        svcs = [self._svc("a"), self._svc("b"), {"name": "c"}]
        states = {"a": {"state": "behind", "behind": 2},
                  "b": {"state": "current"},
                  "c": {"state": "na"}}
        with mock.patch.dict(settings.raw, {"services": svcs}), \
             mock.patch.object(main.preview, "sync_state", side_effect=lambda s, base=None: states[s["name"]]), \
             mock.patch.object(main.db, "count_status_since", return_value=1):
            body = main.summary(_=None)
        self.assertEqual(body["counts"]["total"], 3)
        self.assertEqual(body["counts"]["behind"], 1)
        self.assertEqual(body["counts"]["current"], 1)
        self.assertEqual(body["counts"]["failures_24h"], 1)
        self.assertEqual(body["services"]["a"]["behind"], 2)

    def test_cache_hit_does_not_requery_remote(self):
        svcs = [self._svc("a")]
        calls = []

        def fake(svc, base=None):
            calls.append(svc["name"])
            return {"state": "current"}

        with mock.patch.dict(settings.raw, {"services": svcs}), \
             mock.patch.object(main.preview, "sync_state", side_effect=fake), \
             mock.patch.object(main.db, "last_success_commit", return_value="e" * 40), \
             mock.patch.object(main.db, "count_status_since", return_value=0):
            main.summary(_=None)
            main.summary(_=None)
        self.assertEqual(len(calls), 1)

    def test_unknown_cached_short(self):
        self.assertEqual(main.SYNC_TTL_UNKNOWN < main.SYNC_TTL_SEC, True)


if __name__ == "__main__":
    unittest.main()
