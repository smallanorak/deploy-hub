"""版本轮转清理：jar/static 按目录保留最近 N 份；docker 镜像按标签保留最近 N 个。"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path
from typing import Callable, Optional


def rotate_dirs(base: Path, keep: int, log: Callable[[str], None]) -> None:
    """保留 base 下最新的 keep 个版本目录，删除其余（按目录名时间戳排序）。"""
    if not base.exists():
        return
    dirs = [p for p in base.iterdir() if p.is_dir() and p.name != "current"]
    dirs.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    for old in dirs[keep:]:
        log(f"[cleanup] 删除旧版本 {old.name}（保留最近 {keep} 份）")
        _rmtree(old, log)


def prune_legacy_dirs(web_root: Path, keep: int, log: Callable[[str], None]) -> int:
    """清理 symlink 切换时留下的 <web_root>.legacy-<时间戳> 目录。

    web_root 从实体目录改成软链时会留一份老内容；不清理的话，一次前端改版就是
    一整个 dist 目录堆在 /var/www 下。
    """
    if not web_root.parent.exists():
        return 0
    # legacy-*：实体目录改软链时留的；pre-rollback-*：回滚前另存的；
    # new-*：copy 模式原子切换时崩在中途留下的临时目录
    patterns = [f"{web_root.name}.legacy-*", f"{web_root.name}.pre-rollback-*",
                f"{web_root.name}.new-*"]
    legacy: list[Path] = []
    for pattern in patterns:
        try:
            legacy.extend(p for p in web_root.parent.glob(pattern) if p.is_dir())
        except OSError as exc:  # pragma: no cover
            log(f"[cleanup] 列出 {pattern} 失败，跳过: {exc}")
    if not legacy:
        return 0
    legacy.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    removed = 0
    for old in legacy[max(keep, 1):]:
        log(f"[cleanup] 删除历史静态目录 {old.name}（保留最近 {keep} 份）")
        _rmtree(old, log)
        removed += 1
    return removed


def _rmtree(path: Path, log: Callable[[str], None]) -> None:
    import shutil
    try:
        shutil.rmtree(path, ignore_errors=True)
    except Exception as exc:  # pragma: no cover
        log(f"[cleanup] 删除 {path} 失败: {exc}")


def prune_bak_files(install_dir: Path, keep: int, log: Callable[[str], None]) -> int:
    """清理 install_dir 里的历史包备份，保留最近 keep 份。

    覆盖四种命名：平台自己写的 app.jar.bak.<epoch>，手动回滚前另存的
    app.jar.pre-rollback.<epoch>，以及历史手工流程留下的 app.jar.bak-<时间戳> /
    app.jar.prev，否则老文件永远不会被轮转掉。
    """
    candidates: dict[Path, float] = {}
    for pattern in ("app.jar.bak.*", "app.jar.bak-*", "app.jar.prev",
                    "app.jar.pre-rollback.*"):
        try:
            for p in install_dir.glob(pattern):
                if p.is_file():
                    candidates[p] = p.stat().st_mtime
        except OSError as exc:  # pragma: no cover
            log(f"[cleanup] 列出备份失败，跳过: {exc}")
    baks = sorted(candidates, key=lambda p: candidates[p], reverse=True)
    removed = 0
    for old in baks[max(keep, 1):]:
        try:
            old.unlink()
            removed += 1
        except OSError as exc:
            log(f"[cleanup] 删除备份 {old.name} 失败: {exc}")
    return removed


def prune_logs(log_dir: Path, keep_days: int, min_keep: int,
               log: Callable[[str], None]) -> int:
    """按天数清理发布日志，但至少保留最近 min_keep 份，避免把排障依据删光。"""
    if keep_days <= 0 or not log_dir.exists():
        return 0
    import time as _time
    now = _time.time()
    files = sorted(log_dir.glob("*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
    removed = 0
    for path in files[min_keep:]:
        try:
            if now - path.stat().st_mtime < keep_days * 86400:
                continue
            path.unlink()
            removed += 1
        except OSError as exc:  # pragma: no cover
            log(f"[cleanup] 删除日志 {path.name} 失败: {exc}")
    return removed


def prune_docker_images(patterns: list[str], keep: int,
                       log: Callable[[str], None],
                       run: Optional[Callable[[str], int]] = None) -> None:
    """按 image_patterns（支持 name:* 通配）保留最近 keep 个标签，删除旧标签。"""
    if not patterns:
        return
    cmd = ["docker", "images", "--format", "{{.Repository}}:{{.Tag}}\t{{.CreatedAt}}"]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, check=True)
    except Exception as exc:
        log(f"[cleanup] 读取 docker 镜像失败，跳过镜像轮转: {exc}")
        return

    rows: list[tuple[str, str]] = []
    for line in out.stdout.splitlines():
        name, _, created = line.partition("\t")
        if name and name != "<none>:<none>":
            rows.append((name.strip(), created.strip()))

    for pattern in patterns:
        regex = "^" + re.escape(pattern).replace(r"\:\*", r":.*") + "$"
        matched = [r for r in rows if re.match(regex, r[0])]
        matched.sort(key=lambda r: r[1], reverse=True)
        for old_name, _ in matched[keep:]:
            log(f"[cleanup] 删除旧镜像 {old_name}（保留最近 {keep} 个）")
            try:
                subprocess.run(["docker", "rmi", "-f", old_name],
                               capture_output=True, text=True)
            except Exception as exc:  # pragma: no cover
                log(f"[cleanup] 删除镜像 {old_name} 失败: {exc}")
