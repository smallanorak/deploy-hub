"""Git webhook：签名校验、事件解析、分支/路径过滤。

只做纯函数，不碰数据库与 runner，方便单测。
"""
from __future__ import annotations

import fnmatch
import hashlib
import hmac
import json
from typing import Any, Optional

PROVIDERS = ("github", "gitee", "gitlab", "generic")

# 各家的签名头与事件头
_SIGN_HEADER = {
    "github": "x-hub-signature-256",
    "gitee": "x-gitee-token",
    "gitlab": "x-gitlab-token",
    "generic": "x-deploy-token",
}
_EVENT_HEADER = {
    "github": "x-github-event",
    "gitee": "x-gitee-event",
    "gitlab": "x-gitlab-event",
}
_PUSH_EVENT = {
    "github": "push",
    "gitee": "Push Hook",
    "gitlab": "Push Hook",
}


def config(service: dict) -> dict:
    return (service.get("webhook") or {})


def enabled(service: dict) -> bool:
    return bool(config(service).get("enabled", False))


def provider(service: dict) -> str:
    p = str(config(service).get("provider") or "generic").strip().lower()
    return p if p in PROVIDERS else "generic"


def secret_of(service: dict) -> str:
    return str(config(service).get("secret") or "").strip()


def verify(service: dict, headers: dict, body: bytes) -> tuple[bool, str]:
    """签名/令牌校验。headers 需为小写键。"""
    provider_name = provider(service)
    secret = secret_of(service)
    if not secret:
        return False, "服务未配置 webhook.secret，拒绝接收"

    header_name = _SIGN_HEADER[provider_name]
    provided = (headers.get(header_name) or "").strip()
    if not provided:
        return False, f"缺少签名请求头 {header_name}"

    if provider_name == "github":
        expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(provided, expected):
            return False, "签名不匹配"
        return True, ""

    if not hmac.compare_digest(provided, secret):
        return False, "令牌不匹配"
    return True, ""


def is_push_event(service: dict, headers: dict, payload: dict) -> bool:
    provider_name = provider(service)
    if provider_name == "generic":
        return True
    header_name = _EVENT_HEADER.get(provider_name)
    if header_name:
        got = (headers.get(header_name) or "").strip()
        want = _PUSH_EVENT.get(provider_name, "push")
        # GitLab 的 X-Gitlab-Event 是 "Push Hook"，也接受 object_kind 判断
        if got and got.lower() == str(want).lower():
            return True
        if got and provider_name == "github":
            return False
        if got and provider_name == "gitlab":
            return str(payload.get("object_kind") or "").lower() == "push"
        if got and provider_name == "gitee":
            return got.lower().startswith("push")
    if provider_name == "gitlab":
        return str(payload.get("object_kind") or "").lower() == "push"
    return True


def parse(service: dict, payload: dict) -> dict[str, Any]:
    """抽出统一字段：branch / commit / changed_paths / deleted。"""
    provider_name = provider(service)
    ref = str(payload.get("ref") or "")
    branch = ref.split("refs/heads/", 1)[1] if "refs/heads/" in ref else str(
        payload.get("branch") or "").strip()

    commit = ""
    if provider_name == "generic":
        commit = str(payload.get("commit") or payload.get("after") or "").strip()
    else:
        commit = str(payload.get("after") or payload.get("checkout_sha") or "").strip()
        if not commit and isinstance(payload.get("head_commit"), dict):
            commit = str(payload["head_commit"].get("id") or "").strip()

    changed: list[str] = []
    explicit = payload.get("changed_paths")
    if isinstance(explicit, list):
        changed.extend(str(x) for x in explicit if x)
    for c in (payload.get("commits") or []):
        if not isinstance(c, dict):
            continue
        for key in ("added", "modified", "removed"):
            for p in (c.get(key) or []):
                if p:
                    changed.append(str(p))
    head = payload.get("head_commit")
    if isinstance(head, dict):
        for key in ("added", "modified", "removed"):
            for p in (head.get(key) or []):
                if p:
                    changed.append(str(p))

    # 只有明确标了 deleted、或 GitHub 删分支那种全 0 提交，才算删除事件。
    # generic 触发常常只带 commit 不带分支，以前会被当成分支删除直接忽略。
    zero = bool(commit) and set(commit) == {"0"}
    deleted = bool(payload.get("deleted")) or zero
    return {
        "branch": branch,
        "commit": commit,
        "changed_paths": sorted(set(changed)),
        "deleted": deleted,
    }


def branch_allowed(service: dict, branch: str) -> bool:
    filters = config(service).get("branch_filter") or []
    if isinstance(filters, str):
        filters = [filters]
    filters = [str(f).strip() for f in filters if str(f).strip()]
    default_branch = str((service.get("git") or {}).get("branch") or "main").strip()
    if not filters:
        filters = [default_branch]
    return any(fnmatch.fnmatchcase(branch, pat) for pat in filters)


def match_paths(service: dict, changed_paths: list[str]) -> bool:
    """Watch Paths 语义：最后一个匹配的模式说了算；拿不到变更列表时不拦。"""
    patterns = config(service).get("watch_paths") or []
    if isinstance(patterns, str):
        patterns = [patterns]
    patterns = [str(p).strip() for p in patterns if str(p).strip()]
    if not patterns or not changed_paths:
        return True
    for path in changed_paths:
        hit: Optional[bool] = None
        for pat in patterns:
            neg = pat.startswith("!")
            body = pat[1:] if neg else pat
            if fnmatch.fnmatchcase(path, body):
                hit = not neg
        if hit:
            return True
    return False


def allow_ip(service: dict, ip: str) -> bool:
    ips = config(service).get("allow_ips") or []
    if isinstance(ips, str):
        ips = [ips]
    ips = [str(i).strip() for i in ips if str(i).strip()]
    if not ips:
        return True
    return ip in ips


def parse_body(body: bytes) -> dict:
    if not body:
        return {}
    try:
        data = json.loads(body.decode("utf-8", errors="replace"))
    except (ValueError, UnicodeDecodeError):
        return {}
    return data if isinstance(data, dict) else {}