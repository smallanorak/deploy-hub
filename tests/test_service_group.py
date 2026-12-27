"""服务分组字段：只做前端分组展示，校验上不能把整段说明塞进标题。

跑法：python -m unittest tests.test_service_group -v
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.service_store import ConfigError, validate  # noqa: E402


def base(**extra):
    svc = {
        "name": "demo",
        "deploy_type": "static",
        "static": {"source_dir": "./dist", "web_root": "/tmp/web"},
    }
    svc.update(extra)
    return svc


class ServiceGroupCase(unittest.TestCase):
    def test_group_kept_and_stripped(self):
        self.assertEqual(validate(base(group="  业务系统 "))["group"], "业务系统")

    def test_group_absent_is_fine(self):
        self.assertNotIn("group", validate(base()))

    def test_group_empty_string_is_fine(self):
        self.assertEqual(validate(base(group=""))["group"], "")

    def test_group_must_be_string(self):
        with self.assertRaises(ConfigError):
            validate(base(group=123))

    def test_group_too_long(self):
        with self.assertRaises(ConfigError):
            validate(base(group="组" * 41))

    def test_group_length_boundary(self):
        self.assertEqual(len(validate(base(group="组" * 40))["group"]), 40)

    def test_non_archived_static_requires_web_root(self):
        with self.assertRaises(ConfigError):
            validate(base(static={"source_dir": "./dist", "web_root": ""}))

    def test_archived_static_allows_empty_web_root(self):
        svc = validate(base(archived=True, static={"source_dir": "miniprogram", "web_root": ""}))
        self.assertTrue(svc["archived"])

    def test_archived_defaults_false(self):
        self.assertFalse(validate(base())["archived"])

    def test_archived_must_be_bool(self):
        with self.assertRaises(ConfigError):
            validate(base(archived="yes"))

    def test_cache_dirs_must_be_string_list(self):
        with self.assertRaises(ConfigError):
            validate(base(build={"cache_dirs": "node_modules"}))

    def test_cache_dirs_rejects_unsafe_rel(self):
        for rel in ("../escape", "/abs/path", "C:\\abs\\path"):
            with self.assertRaises(ConfigError, msg=rel):
                validate(base(build={"cache_dirs": [rel]}))

    def test_cache_disable_must_be_bool(self):
        with self.assertRaises(ConfigError):
            validate(base(build={"cache_disable": "yes"}))

    def test_cache_config_valid(self):
        svc = validate(base(build={"cache_dirs": ["node_modules"], "cache_disable": False}))
        self.assertEqual(svc["build"]["cache_dirs"], ["node_modules"])


if __name__ == "__main__":
    unittest.main()