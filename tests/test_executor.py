"""执行器超时测试：卡住的命令不能被无限等，且要抛可识别的异常。

跑法：python -m unittest tests.test_executor -v
"""
from __future__ import annotations

import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.executor import ExecutorTimeout, LocalExecutor  # noqa: E402


class ExecutorTimeoutCase(unittest.TestCase):
    def setUp(self):
        self.lines: list[str] = []
        self.tmp = Path(tempfile.mkdtemp(prefix="dh-exec-"))

    def _capture(self, stream: str, line: str) -> None:
        self.lines.append(line)

    def _script(self, body: str) -> str:
        path = self.tmp / "job.py"
        path.write_text(body, encoding="utf-8")
        return f'python "{path}"'

    def test_timeout_kills_and_raises(self):
        cmd = self._script("import time\ntime.sleep(30)\n")
        started = time.monotonic()
        with self.assertRaises(ExecutorTimeout):
            LocalExecutor().run(cmd, self.tmp, {}, self._capture, timeout=1.5)
        self.assertLess(time.monotonic() - started, 15)
        self.assertTrue(any("超过" in line for line in self.lines))

    def test_fast_command_returns_zero(self):
        rc = LocalExecutor().run(self._script("print(1)\n"), self.tmp, {},
                                 self._capture, timeout=60)
        self.assertEqual(rc, 0)
        self.assertIn("1", self.lines)

    def test_failure_returns_nonzero(self):
        rc = LocalExecutor().run(self._script("raise SystemExit(3)\n"), self.tmp, {},
                                 self._capture, timeout=60)
        self.assertEqual(rc, 3)
