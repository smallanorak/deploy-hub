"""发布前变更预览：在弹窗里先说清「这次要发什么」，而不是等构建完翻日志。

数据来源是发布机的本地仓库缓存（`workspace/<service>`），所以：
1. 远端最新提交用 `git ls-remote` 单独问，不依赖本地是否已经 fetch 过；
2. 本地浅克隆里没有上一版提交时，按 base 单独抓一次（`fetch --depth=1 origin <sha>`）；
3. 任何一步失败都返回 `available: False` + 中文原因，绝不阻塞发布。
"""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import Any

from . import db
from .settings import settings

GIT_TIMEOUT = 25
MAX_COMMITS = 20
MAX_FILES = 20
_ENV = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "echo"}
_SHORTSTAT_RE = re.compile(r"(\d+) files? changed(?:, (\d+) insertions?\(\+\))?(?:, (\d+) deletions?\(-\))?")


def _git(repo: Path | None, args: list[str], timeout: float = GIT_TIMEOUT) -> tuple[int, str, str]:
    try:
        r = subprocess.run(["git", *args], cwd=str(repo) if repo else None,
                           capture_output=True, text=True, timeout=timeout, env=_ENV)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 124, "", str(exc)
    return r.returncode, r.stdout.strip(), r.stderr.strip()


def remote_head(url: str, branch: str) -> tuple[str | None, str]:
    """问远端该分支的最新提交，返回 (sha, 错误说明)。"""
    rc, out, err = _git(None, ["ls-remote", "--heads", url, f"refs/heads/{branch}"])
    if rc != 0:
        return None, f"读不到远端分支（{err.splitlines()[-1] if err else '网络或认证失败'}）"
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1].endswith(f"refs/heads/{branch}"):
            return parts[0], ""
    return None, f"远端没有 {branch} 分支"


def _has_commit(repo: Path, sha: str) -> bool:
    rc, _, _ = _git(repo, ["cat-file", "-e", f"{sha}^{{commit}}"])
    return rc == 0


def _ensure_base(repo: Path, base: str, branch: str) -> bool:
    """浅克隆里没有上一版提交时补抓一次，够了就返回 True。"""
    if _has_commit(repo, base):
        return True
    for args in (["fetch", "--depth=1", "origin", base],
                 ["fetch", "--deepen=100", "origin", branch]):
        _git(repo, args, timeout=45)
        if _has_commit(repo, base):
            return True
    return False


def summarize(repo: Path, base: str, head: str) -> dict[str, Any]:
    """对比两个提交，纯 git 逻辑，便于单测。"""
    commits: list[dict[str, str]] = []
    rc, out, err = _git(repo, ["log", f"--max-count={MAX_COMMITS}",
                               "--date=short", "--pretty=format:%h%x09%s%x09%an%x09%ad",
                               f"{base}..{head}"])
    if rc != 0:
        return {"available": False, "reason": "对比提交失败：" + (err.splitlines()[-1] if err else "未知错误")}
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) < 4:
            continue
        commits.append({"hash": parts[0], "subject": parts[1], "author": parts[2], "date": parts[3]})

    rc, count_out, _ = _git(repo, ["rev-list", "--count", f"{base}..{head}"])
    total = int(count_out) if rc == 0 and count_out.isdigit() else len(commits)

    rc, stat_out, _ = _git(repo, ["diff", "--shortstat", base, head])
    files = inserts = deletes = 0
    if rc == 0 and stat_out:
        m = _SHORTSTAT_RE.search(stat_out)
        if m:
            files = int(m.group(1))
            inserts = int(m.group(2) or 0)
            deletes = int(m.group(3) or 0)

    # 改了哪些文件：最多 20 条，够看出这次动了哪块；超出只给总数
    # core.quotepath=false：中文路径不要变成 "\346\226\207..."，界面上要能直接读
    file_list: list[dict[str, str]] = []
    rc, ns_out, _ = _git(repo, ["-c", "core.quotepath=false", "diff", "--name-status", base, head])
    if rc == 0 and ns_out:
        for line in ns_out.splitlines()[:MAX_FILES]:
            parts = line.split("\t")
            if len(parts) >= 2:
                file_list.append({"status": parts[0][:1], "path": parts[-1]})

    return {
        "available": True,
        "from_commit": base,
        "to_commit": head,
        "changed": base != head,
        "commit_count": total,
        "truncated": total > MAX_COMMITS,
        "commits": commits,
        "files_changed": files,
        "insertions": inserts,
        "deletions": deletes,
        "files": file_list,
        # 取不到清单时（比如浅克隆里没有 base）不要把「没列出来」说成「被截断」
        "files_truncated": rc == 0 and files > len(file_list),
    }


def _is_ancestor(repo: Path, base: str, head: str) -> bool:
    rc, _, _ = _git(repo, ["merge-base", "--is-ancestor", base, head])
    return rc == 0


def count_between(repo: Path, base: str, head: str, branch: str) -> int | None:
    """算出 base..head 的提交数；浅克隆里拿不到就逐级 deepen，实在算不出返回 None。

    宁可返回 None 让前端写「有更新」，也不要用浅克隆的残缺图算出 1 这种假数字。
    """
    if not repo.exists():
        return None
    if not _has_commit(repo, base) and not _ensure_base(repo, base, branch):
        return None
    if not _has_commit(repo, head):
        _git(repo, ["fetch", "--depth=1", "origin", branch], timeout=45)
    if not _has_commit(repo, head):
        return None
    for _ in range(3):
        if _is_ancestor(repo, base, head):
            rc, out, _ = _git(repo, ["rev-list", "--count", f"{base}..{head}"])
            if rc == 0 and out.isdigit():
                return int(out)
            return None
        # 历史不连通：再往下挖一层，第三次还不行就认输（避免每次刷页都拉一遍大仓库）
        _git(repo, ["fetch", "--deepen=50", "origin", branch], timeout=60)
    return None


def sync_state(service: dict[str, Any], base: str | None = None) -> dict[str, Any]:
    """线上版本 vs 远端最新提交，给卡片状态点用；永远返回可渲染的 dict。"""
    git_cfg = service.get("git") or {}
    url = (git_cfg.get("url") or "").strip()
    branch = (git_cfg.get("branch") or "main").strip() or "main"
    if not url:
        return {"state": "na", "reason": "未配置 git，没有同步概念"}

    head, why = remote_head(url, branch)
    if not head:
        return {"state": "unknown", "reason": why, "branch": branch}

    base = base or db.last_success_commit(service["name"], "")
    if not base:
        return {"state": "first", "head": head, "branch": branch, "reason": "还没有成功发布记录"}
    if base == head:
        return {"state": "current", "head": head, "last_commit": base, "branch": branch, "behind": 0}

    behind = count_between(settings.workspace_dir / service["name"], base, head, branch)
    return {"state": "behind", "head": head, "last_commit": base, "branch": branch, "behind": behind}


def compute(service: dict[str, Any], branch: str) -> dict[str, Any]:
    """接口层入口：永远返回一个可渲染的 dict，失败也带中文 reason。"""
    git_cfg = service.get("git") or {}
    url = (git_cfg.get("url") or "").strip()
    if not url:
        return {"available": False, "reason": "该服务没有配置 git，发布前预览不适用"}

    head, why = remote_head(url, branch)
    if not head:
        return {"available": False, "reason": why}

    base = db.last_success_commit(service["name"], "")
    if not base:
        return {"available": False, "reason": "还没有成功发布记录，首次发布只能整体拉取",
                "to_commit": head}
    if base == head:
        return {"available": True, "from_commit": base, "to_commit": head, "changed": False,
                "commit_count": 0, "truncated": False, "commits": [],
                "files_changed": 0, "insertions": 0, "deletions": 0}

    repo = settings.workspace_dir / service["name"]
    if not repo.exists():
        return {"available": False, "reason": "发布机上还没有这个仓库（首次发布），无法预览",
                "to_commit": head}
    if not _ensure_base(repo, base, branch):
        return {"available": False,
                "reason": f"本地仓库缺少上一版提交 {base[:8]}（浅克隆），暂时无法对比",
                "to_commit": head}
    if not _has_commit(repo, head):
        _git(repo, ["fetch", "--depth=1", "origin", branch], timeout=45)

    out = summarize(repo, base, head)
    out["to_commit"] = head
    return out