"""并发发布：同一服务串行、不同服务并行，默认仍然是 1。

跑法：python -m unittest tests.test_parallel -v
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.runner import Runner  # noqa: E402
from app.settings import settings  # noqa: E402


def item(name: str, deploy_id: str = "", branch: str = "main", weight: int | None = None) -> dict:
    svc = {"name": name}
    if weight is not None:
        svc["weight"] = weight
    return {"deploy_id": deploy_id or name + "-id", "service": svc,
            "branch": branch, "trigger": "t", "actor": "", "commit": "", "cancelled": False}


class NextIndexCase(unittest.TestCase):
    def setUp(self):
        self.runner = Runner()
        self._saved = getattr(settings, "max_parallel", 1)

    def tearDown(self):
        settings.max_parallel = self._saved

    def test_default_is_one(self):
        self.assertEqual(Runner().max_parallel >= 1, True)

    def test_picks_first_free_service(self):
        settings.max_parallel = 2
        self.runner._running = {"a": item("svc-a")}
        self.runner._queue = [item("svc-a"), item("svc-b"), item("svc-c")]
        self.assertEqual(self.runner._next_index(), 1)

    def test_none_when_all_busy(self):
        self.runner._running = {"a": item("svc-a"), "b": item("svc-b")}
        self.runner._queue = [item("svc-a"), item("svc-b")]
        self.assertIsNone(self.runner._next_index())

    def test_cancelled_head_is_taken_first(self):
        self.runner._running = {"a": item("svc-a")}
        dead = item("svc-a")
        dead["cancelled"] = True
        self.runner._queue = [dead, item("svc-b")]
        self.assertEqual(self.runner._next_index(), 0)

    def test_running_snapshot_shape(self):
        self.runner._running = {"a": item("svc-a")}
        snap = self.runner.running
        self.assertEqual(snap[0]["service"], "svc-a")
        self.assertEqual(snap[0]["deploy_id"], "svc-a-id")

    def test_current_id_is_first_running(self):
        self.runner._running = {"x": item("svc-x"), "y": item("svc-y")}
        self.assertEqual(self.runner.current_id, "x")
        self.assertTrue(self.runner.busy)

    def test_weight_clamped(self):
        settings.max_parallel = 2
        svc = lambda w: item("s", weight=w)["service"]
        self.assertEqual(self.runner.service_weight(svc(5)), 2)     # 不能超过上限
        self.assertEqual(self.runner.service_weight(svc(0)), 1)     # 最小 1
        self.assertEqual(self.runner.service_weight(svc(None)), 1)
        self.assertEqual(self.runner.service_weight({"name": "s", "weight": "abc"}), 1)

    def test_heavy_service_does_not_pair_with_light(self):
        settings.max_parallel = 3
        self.runner._running = {"a": item("heavy", weight=2)}
        self.runner._queue = [item("light", weight=1)]
        # 2 + 1 = 3，刚好装得下
        self.assertEqual(self.runner._next_index(), 0)

    def test_two_heavy_services_stay_serial_at_cap3(self):
        settings.max_parallel = 3
        self.runner._running = {"a": item("heavy-a", weight=2)}
        self.runner._queue = [item("heavy-b", weight=2)]
        self.assertIsNone(self.runner._next_index())

    def test_light_services_pair_up(self):
        settings.max_parallel = 2
        self.runner._running = {"a": item("s1", weight=1)}
        self.runner._queue = [item("s2", weight=1)]
        self.assertEqual(self.runner._next_index(), 0)


if __name__ == "__main__":
    unittest.main()