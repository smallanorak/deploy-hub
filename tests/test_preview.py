"""发布前变更预览：提交列表与改动统计要对得上，失败要给出中文原因。

跑法：python -m unittest tests.test_preview -v
"""
from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import preview  # noqa: E402


def git(repo: Path, *args: str) -> str:
    r = subprocess.run(["git", *args], cwd=str(repo), capture_output=True, text=True, check=True)
    return r.stdout.strip()


class SummarizeCase(unittest.TestCase):
    def setUp(self):
        self.repo = Path(tempfile.mkdtemp(prefix="dh-preview-"))
        git(self.repo, "init", "-q")
        git(self.repo, "config", "user.email", "t@example.com")
        git(self.repo, "config", "user.name", "tester")
        (self.repo / "a.txt").write_text("one\n", encoding="utf-8")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-q", "-m", "feat: 初始化")
        self.base = git(self.repo, "rev-parse", "HEAD")
        (self.repo / "a.txt").write_text("one\ntwo\nthree\n", encoding="utf-8")
        (self.repo / "b.txt").write_text("new\n", encoding="utf-8")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-q", "-m", "fix: 补两行并新增文件")

    def test_commits_and_shortstat(self):
        out = preview.summarize(self.repo, self.base, "HEAD")
        self.assertTrue(out["available"])
        self.assertTrue(out["changed"])
        self.assertEqual(out["commit_count"], 1)
        self.assertEqual(out["commits"][0]["subject"], "fix: 补两行并新增文件")
        self.assertEqual(out["files_changed"], 2)
        self.assertEqual(out["insertions"], 3)
        self.assertEqual(out["deletions"], 0)

    def test_same_commit_not_changed(self):
        out = preview.summarize(self.repo, self.base, self.base)
        self.assertTrue(out["available"])
        self.assertFalse(out["changed"])
        self.assertEqual(out["commit_count"], 0)
        self.assertEqual(out["commits"], [])

    def test_unknown_base_reports_reason(self):
        out = preview.summarize(self.repo, "0" * 40, "HEAD")
        self.assertFalse(out["available"])
        self.assertIn("对比提交失败", out["reason"])

    def test_truncated_marks_flag(self):
        for i in range(preview.MAX_COMMITS + 3):
            (self.repo / "a.txt").write_text(f"line {i}\n", encoding="utf-8")
            git(self.repo, "add", ".")
            git(self.repo, "commit", "-q", "-m", f"chore: {i}")
        out = preview.summarize(self.repo, self.base, "HEAD")
        self.assertTrue(out["truncated"])
        self.assertEqual(len(out["commits"]), preview.MAX_COMMITS)
        self.assertGreater(out["commit_count"], preview.MAX_COMMITS)


class ComputeCase(unittest.TestCase):
    def test_no_git_configured(self):
        out = preview.compute({"name": "demo"}, "main")
        self.assertFalse(out["available"])
        self.assertIn("没有配置 git", out["reason"])

    def test_unreachable_remote(self):
        out = preview.compute({"name": "demo", "git": {"url": "https://example.invalid/x.git"}},
                              "main")
        self.assertFalse(out["available"])
        self.assertTrue(out["reason"])


if __name__ == "__main__":
    unittest.main()