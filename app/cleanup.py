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


def _rmtree(path: Path, log: Callable[[str], None]) -> None:
    import shutil
    try:
        shutil.rmtree(path, ignore_errors=True)
    except Exception as exc:  # pragma: no cover
        log(f"[cleanup] 删除 {path} 失败: {exc}")


def prune_bak_files(install_dir: Path, keep: int, log: Callable[[str], None]) -> int:
    """清理 install_dir 下的 app.jar.bak.<ts>，保留最近 keep 份。

    releases 目录有轮转，装在 install_dir 的备份以前没人管，一次一个 50MB，几个月就是几百 MB。
    """
    try:
        baks = sorted(install_dir.glob("app.jar.bak.*"),
                      key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError as exc:  # pragma: no cover
        log(f"[cleanup] 列出备份失败，跳过: {exc}")
        return 0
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
