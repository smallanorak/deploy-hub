"""SSE 回放的 offset 切片：前端已回填的日志不能再来一遍。

跑法：python -m unittest tests.test_stream_offset -v
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.main import _stream_slice  # noqa: E402


class StreamSliceCase(unittest.TestCase):
    def test_no_offset_replays_all(self):
        self.assertEqual(_stream_slice(["a", "b"], False, 0), ["a", "b"])

    def test_offset_skips_prefilled_lines(self):
        # 前端已经显示 a/b，订阅时发布已结束，后端只该补 c
        self.assertEqual(_stream_slice(["a", "b", "c"], False, 2), ["c"])

    def test_offset_beyond_log_yields_nothing(self):
        self.assertEqual(_stream_slice(["a", "b"], False, 5), [])

    def test_negative_offset_treated_as_zero(self):
        self.assertEqual(_stream_slice(["a"], False, -3), ["a"])

    def test_truncated_log_ignores_offset(self):
        # 截断后行号对不上，整段重放并带提示，避免切错行
        out = _stream_slice(["x", "y"], True, 2)
        self.assertEqual(len(out), 3)
        self.assertIn("仅回放最后 2 行", out[0])
        self.assertEqual(out[1:], ["x", "y"])

    def test_returns_copy_not_same_list(self):
        lines = ["a"]
        out = _stream_slice(lines, False, 0)
        out.append("b")
        self.assertEqual(lines, ["a"])


if __name__ == "__main__":
    unittest.main()