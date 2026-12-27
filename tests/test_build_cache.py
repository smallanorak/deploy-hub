"""构建缓存：命中还原、miss 回写、锁变化失效、disable 跳过、越界拒绝、孤儿清理。

跑法：python -m unittest tests.test_build_cache -v
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import build_cache  # noqa: E402


def _make_repo(root: Path, lock: str, dep_file: str) -> Path:
    workdir = root / "repo"
    workdir.mkdir(parents=True, exist_ok=True)
    (workdir / "package-lock.json").write_text(lock, encoding="utf-8")
    nm = workdir / "node_modules"
    nm.mkdir(exist_ok=True)
    (nm / "a.js").write_text(dep_file, encoding="utf-8")
    return workdir


class BuildCacheCase(unittest.TestCase):
    def _logs(self) -> list[str]:
        return []

    def test_first_miss_then_persist(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            workdir = _make_repo(root, "v1", "1")
            cache_root = root / ".cache" / "demo"
            build = {"cache_dirs": ["node_modules"]}
            logs: list[str] = []
            res = build_cache.prepare(build, workdir, cache_root, logs.append)
            self.assertEqual(res["node_modules"]["status"], "miss")
            build_cache.persist(build, workdir, cache_root, logs.append)
            self.assertTrue((cache_root / "node_modules" / "a.js").exists())
            self.assertTrue((cache_root / "node_modules" / ".lock-hash").is_file())

    def test_second_run_hit_restores_cache(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            workdir = _make_repo(root, "v1", "1")
            cache_root = root / ".cache" / "demo"
            build = {"cache_dirs": ["node_modules"]}
            logs: list[str] = []
            build_cache.prepare(build, workdir, cache_root, logs.append)
            build_cache.persist(build, workdir, cache_root, logs.append)
            # 模拟工作区依赖被改动，命中后应被缓存内容还原覆盖
            (workdir / "node_modules" / "a.js").write_text("dirty", encoding="utf-8")
            res = build_cache.prepare(build, workdir, cache_root, logs.append)
            self.assertEqual(res["node_modules"]["status"], "hit")
            self.assertEqual((workdir / "node_modules" / "a.js").read_text(encoding="utf-8"), "1")

    def test_lock_change_invalidates_cache(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            workdir = _make_repo(root, "v1", "1")
            cache_root = root / ".cache" / "demo"
            build = {"cache_dirs": ["node_modules"]}
            logs: list[str] = []
            build_cache.prepare(build, workdir, cache_root, logs.append)
            build_cache.persist(build, workdir, cache_root, logs.append)
            # 锁文件变化：缓存应判失效并清空实体
            (workdir / "package-lock.json").write_text("v2", encoding="utf-8")
            res = build_cache.prepare(build, workdir, cache_root, logs.append)
            self.assertEqual(res["node_modules"]["status"], "miss")
            self.assertFalse((cache_root / "node_modules").exists())

    def test_disable_skips_restore_and_persist(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            workdir = _make_repo(root, "v1", "1")
            cache_root = root / ".cache" / "demo"
            build = {"cache_dirs": ["node_modules"], "cache_disable": True}
            logs: list[str] = []
            res = build_cache.prepare(build, workdir, cache_root, logs.append)
            self.assertEqual(res["node_modules"]["status"], "disabled")
            build_cache.persist(build, workdir, cache_root, logs.append)
            self.assertFalse(cache_root.exists())

    def test_unsafe_rel_rejected(self):
        with self.assertRaises(ValueError):
            build_cache._safe_rel("../escape")
        with self.assertRaises(ValueError):
            build_cache._safe_rel("/abs/path")

    def test_prune_removes_orphan_cache(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            cr = Path(td) / ".cache"
            (cr / "svcA").mkdir(parents=True)
            (cr / "svcB").mkdir()
            logs: list[str] = []
            removed = build_cache.prune(cr, {"svcA"}, logs.append)
            self.assertEqual(removed, 1)
            self.assertTrue((cr / "svcA").exists())
            self.assertFalse((cr / "svcB").exists())


if __name__ == "__main__":
    unittest.main()
