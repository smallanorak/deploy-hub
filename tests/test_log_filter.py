"""N2 日志后端过滤：关键字 / 阶段 / 错误 / 尾部行数纯函数测试。

跑法：python -m unittest tests.test_log_filter -v
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import db, main  # noqa: E402
from app.auth import User  # noqa: E402
from app.main import _filter_log_lines  # noqa: E402


LINES = [
    "[checkout] 拉取代码 main",
    "[preflight] 磁盘空间检查通过",
    "[build] mvn package 开始",
    "[build] 编译失败：ERROR 退出码 1",
    "[deploy] 同步产物到线上",
    "[healthcheck] 探活 200",
    "[error] 部署异常 Traceback 报错",
    "[static] 拷贝前端静态资源",
]


class FilterLogCase(unittest.TestCase):
    def test_no_filter_keeps_all(self):
        out, matched = _filter_log_lines(LINES)
        self.assertEqual(out, LINES)
        self.assertEqual(matched, len(LINES))

    def test_q_match_case_insensitive(self):
        out, matched = _filter_log_lines(LINES, q="MVN")
        self.assertEqual(out, ["[build] mvn package 开始"])
        self.assertEqual(matched, 1)

    def test_q_no_match(self):
        out, matched = _filter_log_lines(LINES, q="不存在的关键字")
        self.assertEqual(out, [])
        self.assertEqual(matched, 0)

    def test_stage_single(self):
        out, matched = _filter_log_lines(LINES, stages={"build"})
        self.assertEqual(out, [l for l in LINES if l.startswith("[build]")])
        self.assertEqual(matched, 2)

    def test_stage_multi_or(self):
        out, _ = _filter_log_lines(LINES, stages={"checkout", "static"})
        self.assertEqual(out, ["[checkout] 拉取代码 main", "[static] 拷贝前端静态资源"])

    def test_stage_no_match(self):
        out, matched = _filter_log_lines(LINES, stages={"notify"})
        self.assertEqual(out, [])
        self.assertEqual(matched, 0)

    def test_errors_only(self):
        out, matched = _filter_log_lines(LINES, errors_only=True)
        self.assertEqual(out, [
            "[build] 编译失败：ERROR 退出码 1",
            "[error] 部署异常 Traceback 报错",
        ])
        self.assertEqual(matched, 2)

    def test_tail_keeps_last_n(self):
        out, matched = _filter_log_lines(LINES, tail=3)
        self.assertEqual(out, LINES[-3:])
        self.assertEqual(matched, 3)

    def test_combined_and(self):
        # q 命中 build，且阶段为 build
        out, matched = _filter_log_lines(LINES, q="编译", stages={"build"})
        self.assertEqual(out, ["[build] 编译失败：ERROR 退出码 1"])
        self.assertEqual(matched, 1)

    def test_tail_invalid_treated_as_no_tail(self):
        out, matched = _filter_log_lines(LINES, tail="abc")  # type: ignore[arg-type]
        self.assertEqual(out, LINES)
        self.assertEqual(matched, len(LINES))

    def test_empty_q_does_not_filter(self):
        out, matched = _filter_log_lines(LINES, q="   ")
        self.assertEqual(out, LINES)
        self.assertEqual(matched, len(LINES))

    def test_invalid_tail_and_blank_q_return_full(self):
        tmp = Path(tempfile.mkdtemp(prefix="dh-n2-")) / "x.log"
        tmp.write_text("alpha\nbeta\n", encoding="utf-8")
        with mock.patch.object(db, "get_deploy", return_value={"id": "x"}), \
                mock.patch.object(db, "log_path", return_value=tmp):
            resp = main.deploy_log("x", 0, q="   ", tail="abc", _=User(name="t", role="viewer"))
        self.assertEqual(resp.status_code, 200)
        self.assertIn("alpha", resp.body.decode("utf-8"))
        self.assertIn("beta", resp.body.decode("utf-8"))


if __name__ == "__main__":
    unittest.main()
