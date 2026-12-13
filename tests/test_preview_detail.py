"""变更预览：提交列表与改动文件清单。

跑法：python -m unittest tests.test_preview_detail -v
"""
from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import preview  # noqa: E402


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=str(repo), check=True,
                          capture_output=True, text=True).stdout.strip()


class PreviewDetailCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.repo = Path(tempfile.mkdtemp(prefix="dh-preview-"))
        _git(cls.repo, "init", "-q")
        _git(cls.repo, "config", "user.email", "t@example.com")
        _git(cls.repo, "config", "user.name", "tester")
        (cls.repo / "a.txt").write_text("one\n", encoding="utf-8")
        _git(cls.repo, "add", ".")
        _git(cls.repo, "commit", "-q", "-m", "first")
        cls.base = _git(cls.repo, "rev-parse", "HEAD")
        (cls.repo / "a.txt").write_text("one\ntwo\n", encoding="utf-8")
        (cls.repo / "b.txt").write_text("new\n", encoding="utf-8")
        (cls.repo / "说明.txt").write_text("中文路径\n", encoding="utf-8")
        _git(cls.repo, "add", ".")
        _git(cls.repo, "commit", "-q", "-m", "second")
        cls.head = _git(cls.repo, "rev-parse", "HEAD")

    def test_files_listed(self):
        out = preview.summarize(self.repo, self.base, self.head)
        self.assertTrue(out["available"])
        files = {f["path"]: f["status"] for f in out["files"]}
        self.assertEqual(files.get("a.txt"), "M")
        self.assertEqual(files.get("b.txt"), "A")
        # 中文路径要原样返回，不能被 git 转成八进制转义
        self.assertEqual(files.get("说明.txt"), "A")
        self.assertEqual(out["files_changed"], 3)

    def test_same_commit_no_diff(self):
        out = preview.summarize(self.repo, self.head, self.head)
        self.assertFalse(out["changed"])
        self.assertEqual(out["files"], [])

    def test_files_truncated_flag(self):
        out = preview.summarize(self.repo, self.base, self.head)
        self.assertFalse(out["files_truncated"])


if __name__ == "__main__":
    unittest.main()