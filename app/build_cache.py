"""构建依赖目录缓存：构建前还原、成功后回写，按锁文件哈希判定命中/失效。

缓存实体放在 workspace/.cache/<服务名>/<slug>，与仓库工作区隔离；checkout 的
`git clean -fdx` 不会清理缓存目录。缓存只覆盖 workdir 内可再生的依赖目录（如
node_modules），不承载构建产物，也不替代全局 Maven/npm 下载缓存。
"""
from __future__ import annotations

import hashlib
import re
import shutil
from pathlib import Path
from typing import Any, Callable, Optional

# 前端锁文件；Maven 本地仓库不在本模块缓存范围内
LOCK_FILES = ("package-lock.json", "npm-shrinkwrap.json", "yarn.lock", "pnpm-lock.yaml")

Log = Callable[[str], None]


def _slug(rel: str) -> str:
    """相对路径转安全目录名：/ 与 . 统一替换为 _。"""
    return "".join("_" if c in "/." else c for c in rel.strip())


def _safe_rel(rel: str) -> Path:
    """校验缓存相对路径不得越出 workdir；返回相对 Path。"""
    s = str(rel).strip()
    p = Path(s)
    is_abs = p.is_absolute() or s.startswith(("/", "\\")) or bool(re.match(r"^[A-Za-z]:", s))
    if is_abs:
        raise ValueError(f"cache_dirs 路径必须相对 workdir，不能是绝对路径：{rel}")
    if ".." in p.parts:
        raise ValueError(f"cache_dirs 路径不允许向上越界：{rel}")
    return p


def _lock_files(workdir: Path) -> list[Path]:
    """workdir 本身及一级子目录下的锁文件（覆盖单包与简单多模块前端）。"""
    if not workdir.exists():
        return []
    found: list[Path] = []
    for name in LOCK_FILES:
        p = workdir / name
        if p.is_file():
            found.append(p)
    try:
        for child in workdir.iterdir():
            if child.is_dir():
                for name in LOCK_FILES:
                    p = child / name
                    if p.is_file():
                        found.append(p)
    except OSError:
        pass
    return sorted(found, key=lambda p: str(p))


def _lock_hash(workdir: Path) -> str:
    """拼接锁文件内容算 SHA256；无锁文件返回空串（退化为按目录存在性缓存）。"""
    files = _lock_files(workdir)
    if not files:
        return ""
    digest = hashlib.sha256()
    for p in files:
        try:
            digest.update(str(p.relative_to(workdir)).encode("utf-8"))
            digest.update(b"\0")
            digest.update(p.read_bytes())
            digest.update(b"\0")
        except OSError:
            continue
    return digest.hexdigest()


def prepare(build: dict[str, Any], workdir: Path, cache_root: Path,
             log: Log) -> dict[str, dict[str, str]]:
    """构建前还原缓存。返回每个条目的状态：hit / miss / disabled。"""
    cache_dirs = build.get("cache_dirs") or []
    disable = bool(build.get("cache_disable", False))
    result: dict[str, dict[str, str]] = {}
    if disable or not cache_dirs:
        for rel in cache_dirs:
            result[rel] = {"status": "disabled"}
        return result

    lock = _lock_hash(workdir)
    for rel in cache_dirs:
        relp = _safe_rel(rel)
        entity = cache_root / _slug(rel)
        src = workdir / relp
        if not entity.exists():
            log(f"[cache] 无可用缓存，全新构建 {rel}")
            result[rel] = {"status": "miss", "hash": lock}
            continue
        stored = ""
        lock_file = entity / ".lock-hash"
        if lock_file.is_file():
            try:
                stored = lock_file.read_text(encoding="utf-8").strip()
            except OSError:
                stored = ""
        if stored != lock:
            shutil.rmtree(entity, ignore_errors=True)
            log(f"[cache] 锁文件变化，缓存失效重建 {rel}")
            result[rel] = {"status": "miss", "hash": lock}
            continue
        if src.exists():
            shutil.rmtree(src, ignore_errors=True)
        shutil.copytree(entity, src)
        log(f"[cache] 还原 {rel}（命中 lock={lock[:12]}）")
        result[rel] = {"status": "hit", "hash": lock}
    return result


def persist(build: dict[str, Any], workdir: Path, cache_root: Path,
            log: Log) -> None:
    """构建成功后把 workdir 依赖目录回写缓存；失败/取消时不调用。"""
    cache_dirs = build.get("cache_dirs") or []
    disable = bool(build.get("cache_disable", False))
    if disable or not cache_dirs:
        return
    lock = _lock_hash(workdir)
    for rel in cache_dirs:
        relp = _safe_rel(rel)
        src = workdir / relp
        entity = cache_root / _slug(rel)
        if not src.exists():
            continue
        entity.mkdir(parents=True, exist_ok=True)
        shutil.copytree(src, entity, dirs_exist_ok=True)
        try:
            (entity / ".lock-hash").write_text(lock, encoding="utf-8")
        except OSError as exc:
            log(f"[cache] 写入缓存锁标记失败 {rel}: {exc}")
            continue
        log(f"[cache] 回写缓存 {rel}")


def prune(cache_root: Path, service_names: set[str], log: Log) -> int:
    """清理已不在服务清单中的孤儿缓存目录，返回删除数量。"""
    if not cache_root.exists():
        return 0
    removed = 0
    try:
        children = list(cache_root.iterdir())
    except OSError as exc:
        log(f"[cache] 读取缓存目录失败，跳过清理: {exc}")
        return 0
    for child in children:
        if child.is_dir() and child.name not in service_names:
            shutil.rmtree(child, ignore_errors=True)
            log(f"[cache] 清理孤儿缓存 {child.name}")
            removed += 1
    return removed
