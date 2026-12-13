"""webhook 纯函数测试：签名、事件识别、分支与路径过滤。

跑法：python -m unittest tests.test_webhook -v
"""
from __future__ import annotations

import hashlib
import hmac
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import webhook  # noqa: E402

SECRET = "s3cret"


def _svc(provider: str = "github", **hook) -> dict:
    cfg = {"enabled": True, "provider": provider, "secret": SECRET}
    cfg.update(hook)
    return {"name": "demo", "git": {"branch": "main"}, "webhook": cfg}


def _gh_sig(body: bytes, secret: str = SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


class VerifyTest(unittest.TestCase):
    def test_github_signature_ok(self):
        body = b'{"ref":"refs/heads/main"}'
        ok, msg = webhook.verify(_svc(), {"x-hub-signature-256": _gh_sig(body)}, body)
        self.assertTrue(ok, msg)

    def test_github_signature_tampered_body_rejected(self):
        body = b'{"ref":"refs/heads/main"}'
        sig = _gh_sig(body)
        ok, msg = webhook.verify(_svc(), {"x-hub-signature-256": sig}, body + b" ")
        self.assertFalse(ok)
        self.assertIn("签名", msg)

    def test_github_signature_wrong_secret_rejected(self):
        body = b"{}"
        ok, _ = webhook.verify(_svc(), {"x-hub-signature-256": _gh_sig(body, "other")}, body)
        self.assertFalse(ok)

    def test_missing_header_rejected(self):
        ok, msg = webhook.verify(_svc(), {}, b"{}")
        self.assertFalse(ok)
        self.assertIn("x-hub-signature-256", msg)

    def test_empty_secret_rejects_everything(self):
        svc = _svc(secret="")
        ok, msg = webhook.verify(svc, {"x-hub-signature-256": "sha256=x"}, b"{}")
        self.assertFalse(ok)
        self.assertIn("secret", msg)

    def test_gitee_token_compare(self):
        svc = _svc("gitee")
        self.assertTrue(webhook.verify(svc, {"x-gitee-token": SECRET}, b"{}")[0])
        self.assertFalse(webhook.verify(svc, {"x-gitee-token": "nope"}, b"{}")[0])

    def test_unknown_provider_falls_back_to_generic(self):
        svc = _svc("bitbucket")
        self.assertEqual(webhook.provider(svc), "generic")
        self.assertTrue(webhook.verify(svc, {"x-deploy-token": SECRET}, b"{}")[0])


class EventTest(unittest.TestCase):
    def test_github_push_detected(self):
        self.assertTrue(webhook.is_push_event(
            _svc(), {"x-github-event": "push"}, {"ref": "refs/heads/main"}))

    def test_github_ping_ignored(self):
        self.assertFalse(webhook.is_push_event(
            _svc(), {"x-github-event": "ping"}, {"zen": "hi"}))

    def test_gitlab_push_hook(self):
        svc = _svc("gitlab")
        self.assertTrue(webhook.is_push_event(
            svc, {"x-gitlab-event": "Push Hook"}, {"object_kind": "push"}))
        self.assertFalse(webhook.is_push_event(
            svc, {"x-gitlab-event": "Merge Request Hook"}, {"object_kind": "merge_request"}))

    def test_generic_always_push(self):
        self.assertTrue(webhook.is_push_event(_svc("generic"), {}, {}))


class ParseTest(unittest.TestCase):
    def test_github_payload(self):
        svc = _svc()
        payload = {
            "ref": "refs/heads/main",
            "after": "a" * 40,
            "commits": [{"added": ["src/A.java"], "modified": ["README.md"], "removed": []}],
            "head_commit": {"id": "a" * 40, "modified": ["pom.xml"]},
        }
        info = webhook.parse(svc, payload)
        self.assertEqual(info["branch"], "main")
        self.assertEqual(info["commit"], "a" * 40)
        self.assertEqual(info["changed_paths"], sorted({"src/A.java", "README.md", "pom.xml"}))
        self.assertFalse(info["deleted"])

    def test_deleted_branch_flagged(self):
        info = webhook.parse(_svc(), {"ref": "refs/heads/feature/x", "deleted": True,
                                      "after": "0" * 40})
        self.assertTrue(info["deleted"])

    def test_all_zero_commit_flagged_deleted(self):
        info = webhook.parse(_svc(), {"ref": "refs/heads/main", "after": "0" * 40})
        self.assertTrue(info["deleted"])

    def test_generic_body(self):
        info = webhook.parse(_svc("generic"), {"branch": "dev", "commit": "abc123",
                                               "changed_paths": ["a/b.java"]})
        self.assertEqual(info["branch"], "dev")
        self.assertEqual(info["commit"], "abc123")
        self.assertEqual(info["changed_paths"], ["a/b.java"])

    def test_generic_without_branch_is_not_deletion(self):
        """自定义 CI 只带 commit 很常见，不能当成删分支静默忽略。"""
        info = webhook.parse(_svc("generic"), {"commit": "abc123"})
        self.assertFalse(info["deleted"])
        self.assertEqual(info["commit"], "abc123")

    def test_bad_json_returns_empty(self):
        self.assertEqual(webhook.parse_body(b"not-json"), {})
        self.assertEqual(webhook.parse_body(b""), {})


class FilterTest(unittest.TestCase):
    def test_branch_filter_glob(self):
        svc = _svc(branch_filter=["main", "release/*"])
        self.assertTrue(webhook.branch_allowed(svc, "main"))
        self.assertTrue(webhook.branch_allowed(svc, "release/1.2"))
        self.assertFalse(webhook.branch_allowed(svc, "dev"))

    def test_branch_filter_defaults_to_git_branch(self):
        svc = _svc()
        self.assertTrue(webhook.branch_allowed(svc, "main"))
        self.assertFalse(webhook.branch_allowed(svc, "dev"))

    def test_watch_paths_hit(self):
        svc = _svc(watch_paths=["src/**", "!src/docs/**"])
        self.assertTrue(webhook.match_paths(svc, ["src/main/A.java"]))
        self.assertFalse(webhook.match_paths(svc, ["src/docs/readme.md"]))
        self.assertFalse(webhook.match_paths(svc, ["README.md"]))

    def test_watch_paths_empty_means_all(self):
        self.assertTrue(webhook.match_paths(_svc(), ["anything.txt"]))
        # 拿不到变更列表时不拦
        self.assertTrue(webhook.match_paths(_svc(watch_paths=["src/**"]), []))

    def test_allow_ips(self):
        svc = _svc(allow_ips=["1.2.3.4"])
        self.assertTrue(webhook.allow_ip(svc, "1.2.3.4"))
        self.assertFalse(webhook.allow_ip(svc, "5.6.7.8"))
        self.assertTrue(webhook.allow_ip(_svc(), "9.9.9.9"))


if __name__ == "__main__":
    unittest.main()