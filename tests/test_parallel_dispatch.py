"""调度器行为验证：不同服务并行、同一服务串行、并发上限生效。

用一个假的 _execute（只睡一会儿）直接压 Runner 的派发循环，
不碰真实发布流水线，跑得快也稳定。
"""
from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.runner import Runner  # noqa: E402
from app.settings import settings  # noqa: E402


def item(name: str, deploy_id: str) -> dict:
    return {"deploy_id": deploy_id, "service": {"name": name}, "branch": "main",
            "trigger": "test", "actor": "", "commit": "", "cancelled": False}


class DispatchCase(unittest.TestCase):
    def setUp(self):
        self._saved = getattr(settings, "max_parallel", 1)

    def tearDown(self):
        settings.max_parallel = self._saved

    def run_scenario(self, jobs, limit, delay=0.15):
        settings.max_parallel = limit
        runner = Runner()
        timeline = []          # (时刻, 事件, 服务名)
        state = {"now": 0}

        async def fake_execute(it):
            svc = it["service"]["name"]
            timeline.append(("start", svc, state["now"]))
            await asyncio.sleep(delay)
            state["now"] += 1
            timeline.append(("end", svc, state["now"]))

        runner._execute = fake_execute

        async def main():
            runner.start()
            runner._queue.extend(jobs)
            runner._wake.set()
            for _ in range(200):
                await asyncio.sleep(0.02)
                if not runner._queue and not runner._running:
                    break

        asyncio.run(main())
        return timeline

    def test_different_services_run_in_parallel(self):
        jobs = [item("a", "a1"), item("b", "b1")]
        timeline = self.run_scenario(jobs, limit=2)
        kinds = [t[0] for t in timeline]
        self.assertEqual(kinds[:2], ["start", "start"])   # 两个都在跑，没有先后结束
        self.assertEqual(sorted(kinds), ["end", "end", "start", "start"])

    def test_limit_one_is_serial(self):
        jobs = [item("a", "a1"), item("b", "b1")]
        timeline = self.run_scenario(jobs, limit=1)
        events = [(t[0], t[1]) for t in timeline]
        self.assertEqual(events, [("start", "a"), ("end", "a"), ("start", "b"), ("end", "b")])

    def test_same_service_is_serial(self):
        jobs = [item("a", "a1"), item("a", "a2")]
        timeline = self.run_scenario(jobs, limit=2)
        events = [(t[0], t[1]) for t in timeline]
        self.assertEqual(events, [("start", "a"), ("end", "a"), ("start", "a"), ("end", "a")])

    def test_limit_caps_concurrency(self):
        jobs = [item("a", "a1"), item("b", "b1"), item("c", "c1")]
        timeline = self.run_scenario(jobs, limit=2)
        events = [t[0] for t in timeline]
        # 前两个结束之前不能出现第三个 start
        self.assertEqual(events.index("end"), 2)


if __name__ == "__main__":
    unittest.main()