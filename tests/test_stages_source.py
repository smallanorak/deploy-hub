"""节点来源标记：显式编排 vs 按部署形态生成。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import service_store  # noqa: E402

LEGACY = {
    "name": "demo",
    "deploy_type": "jar",
    "git": {"url": "https://example.com/demo.git", "branch": "main"},
    "build": {"command": "mvn -B clean package -DskipTests", "artifact": "target/a.jar"},
    "jar": {"runtime": "none"},
    "healthcheck": {"url": "http://127.0.0.1:9000/healthz"},
}


class StagesSourceCase(unittest.TestCase):
    def test_legacy_fields_marked_generated(self):
        svc = service_store.parse_payload({"service": dict(LEGACY)})
        self.assertEqual(svc["stages_source"], "generated")
        # 生成出来的序列也要落盘，节点是唯一事实来源
        self.assertTrue(svc["stages"])

    def test_generated_survives_second_validation(self):
        once = service_store.validate(dict(LEGACY))
        again = service_store.validate(once)
        self.assertEqual(again["stages_source"], "generated")

    def test_explicit_stages_marked_explicit(self):
        stages = [{"type": "source.checkout"},
                  {"type": "build.skip"},
                  {"type": "deploy.jar", "params": {"runtime": "none",
                                                    "artifact": "target/a.jar"}}]
        svc = service_store.parse_payload({"service": dict(LEGACY), "stages": stages})
        self.assertEqual(svc["stages_source"], "explicit")
        self.assertEqual([s["type"] for s in svc["stages"]],
                         ["source.checkout", "build.skip", "deploy.jar"])

    def test_yaml_export_hides_internal_marker(self):
        svc = service_store.parse_payload({"service": dict(LEGACY)})
        self.assertNotIn("stages_source", service_store.as_yaml(svc))

    def test_archived_service_untouched(self):
        svc = service_store.validate({"name": "old", "deploy_type": "static",
                                      "archived": True,
                                      "static": {"source_dir": "dist",
                                                 "web_root": "/tmp/site"}})
        self.assertNotIn("stages_source", svc)


if __name__ == "__main__":
    unittest.main()
