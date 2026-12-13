"""日志尾部截断测试：大日志不能整块读进内存。

跑法：python -m unittest tests.test_logtail -v
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.main import _read_log_tail  # noqa: E402


class LogTailCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="dh-log-"))

    def _write(self, text: str) -> Path:
        p = self.tmp / "a.log"
        p.write_text(text, encoding="utf-8")
        return p

    def test_small_log_untouched(self):
        p = self._write("a\nb\nc\n")
        lines, truncated = _read_log_tail(p)
        self.assertFalse(truncated)
        self.assertEqual(lines, ["a", "b", "c"])

    def test_line_cap_keeps_tail(self):
        text = "\n".join(f"line{i}" for i in range(1, 21)) + "\n"
        lines, truncated = _read_log_tail(self._write(text), max_lines=5)
        self.assertTrue(truncated)
        self.assertEqual(lines[-1], "line20")
        self.assertEqual(len(lines), 5)

    def test_byte_cap_drops_partial_first_line(self):
        # 每行 100 字符，字节上限只够读到中间
        text = "\n".join(f"{i:03d}" + "x" * 97 for i in range(100)) + "\n"
        lines, truncated = _read_log_tail(self._write(text), max_bytes=250)
        self.assertTrue(truncated)
        self.assertEqual(lines[-1], "099" + "x" * 97)
        for line in lines:  # 没有半截行
            self.assertEqual(len(line), 100)