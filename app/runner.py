"""发布编排：checkout → build → deploy → healthcheck → cleanup，全局串行。"""
from __future__ import annotations

import asyncio
import os
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from . import db, events
from .cleanup import rotate_dirs
from .deployers import DISPATCH, wait_health
from .executor import build_executor
from .settings import settings


class BusyError(Exception):
    pass


class Runner:
    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._current_id: Optional[str] = None
        self._cancels: dict[str, threading.Event] = {}

    @property
    def busy(self) -> bool:
        return self._current_id is not None

    @property
    def current_id(self) -> Optional[str]:
        return self._current_id

    def cancel(self, deploy_id: str) -> bool:
        ev = self._cancels.get(deploy_id)
        if ev is None:
            return False
        ev.set()
        return True

    async def trigger(self, service: dict[str, Any], trigger: str) -> str:
        if self.busy:
            raise BusyError(f"已有发布进行中（{self._current_id}），请等待结束后再触发")
        deploy_id = uuid.uuid4().hex[:12]
        self._current_id = deploy_id  # 立即置忙，避免任务调度间隙被重复触发
        asyncio.create_task(self._run(deploy_id, service, trigger))
        return deploy_id

    async def _run(self, deploy_id: str, service: dict[str, Any], trigger: str) -> None:
        await self._lock.acquire()
        self._current_id = deploy_id
        cancel = threading.Event()
        self._cancels[deploy_id] = cancel
        logf = db.log_path(deploy_id).open("a", encoding="utf-8")
        started = time.time()
        db.create_deploy(deploy_id, service["name"], trigger)

        loop = asyncio.get_running_loop()

        closed = False

        def log(line: str) -> None:
            line = line.rstrip()
            if not line or closed:
                return
            try:
                logf.write(line + "\n")
                logf.flush()
            except ValueError:
                return
            loop.call_soon_threadsafe(asyncio.ensure_future,
                                      events.publish(deploy_id, "line", line))

        def on_line(stream: str, line: str) -> None:
            log(f"[{stream}] {line}")

        def exec_sync(cmd: str, cwd: Optional[Path] = None) -> int:
            executor = build_executor(service)
            env = {**(service.get("env", {}) or {})}
            return executor.run(cmd, cwd or ctx.repo_dir, env, on_line, cancel)

        from types import SimpleNamespace

        ctx = SimpleNamespace(
            service=service,
            repo_dir=settings.workspace_dir / service["name"],
            version_dir=settings.releases_dir / service["name"] / datetime.now(
                timezone.utc).strftime("%Y%m%d-%H%M%S"),
            env=dict(service.get("env", {}) or {}),
        )
        status = "success"
        commit: Optional[str] = None
        error: Optional[str] = None

        try:
            # 1) checkout
            await self._stage(deploy_id, "checkout", log, lambda: self._checkout(service, ctx, log, cancel))
            commit = self._commit(ctx.repo_dir)
            await events.publish(deploy_id, "commit", commit or "")

            # 2) build
            build = service.get("build", {}) or {}
            if not build.get("skip", False):
                await self._stage(deploy_id, "build", log,
                                  lambda: self._build(service, ctx, log, exec_sync, cancel))
            else:
                log("[build] 已配置 skip，跳过构建")

            # 3) deploy
            deploy_fn = DISPATCH[service["deploy_type"]]
            ok, msg = await asyncio.to_thread(deploy_fn, _CtxAdapter(ctx, log, exec_sync))
            db.add_step(deploy_id, "deploy", "success" if ok else "failed",
                        db.now_iso(), db.now_iso(), msg)
            if not ok:
                raise RuntimeError(msg)
            log(f"[deploy] {msg}")

            # 4) healthcheck
            ok, msg = await asyncio.to_thread(wait_health, _CtxAdapter(ctx, log, exec_sync))
            db.add_step(deploy_id, "healthcheck", "success" if ok else "failed",
                         db.now_iso(), db.now_iso(), msg)
            if not ok:
                raise RuntimeError(msg)

            # 5) cleanup 轮转
            keep = int(service.get("keep_count", 3))
            if service["deploy_type"] in ("jar", "static"):
                rotate_dirs(settings.releases_dir / service["name"], keep, log)
            db.add_step(deploy_id, "cleanup", "success", db.now_iso(), db.now_iso(),
                        f"保留最近 {keep} 份")

        except Exception as exc:
            status = "failed"
            error = str(exc)
            log(f"[error] {error}")
        finally:
            duration = int((time.time() - started) * 1000)
            db.finish_deploy(deploy_id, status, commit, duration, error)
            closed = True
            logf.close()
            self._cancels.pop(deploy_id, None)
            self._current_id = None
            self._lock.release()
            await events.publish(deploy_id, "done" if status == "success" else "failed",
                                 {"status": status, "commit": commit, "error": error})

    async def _stage(self, deploy_id: str, name: str, log, fn) -> None:
        started = db.now_iso()
        log(f"===== 阶段 {name} 开始 =====")
        try:
            await asyncio.to_thread(fn)
            db.add_step(deploy_id, name, "success", started, db.now_iso(), "")
            log(f"===== 阶段 {name} 成功 =====")
        except Exception as exc:
            db.add_step(deploy_id, name, "failed", started, db.now_iso(), str(exc))
            log(f"===== 阶段 {name} 失败: {exc} =====")
            raise

    # ---- 各阶段实现（同步，在线程里跑） ----

    def _checkout(self, service: dict, ctx: SimpleNamespace, log,
                  cancel: threading.Event) -> None:
        git = service.get("git", {}) or {}
        url = git.get("url")
        branch = git.get("branch", "main")
        if not url:
            log("[checkout] 未配置 git.url，跳过拉取")
            ctx.repo_dir.mkdir(parents=True, exist_ok=True)
            return
        repo = ctx.repo_dir
        if not repo.exists():
            log(f"[checkout] clone {url} (branch {branch}) -> {repo}")
            rc = self._git(f"clone --depth 1 -b {branch} {url} {repo}", log, cancel)
        else:
            log(f"[checkout] 已存在仓库，fetch + reset --hard origin/{branch}")
            rc = self._git(f"fetch origin {branch}", log, cancel, cwd=repo)
            if rc == 0:
                rc = self._git(f"reset --hard origin/{branch}", log, cancel, cwd=repo)
        if rc != 0:
            raise RuntimeError(f"git checkout 失败 (rc={rc})")

    def _build(self, service: dict, ctx: SimpleNamespace, log, exec_sync,
               cancel: threading.Event) -> None:
        build = service.get("build", {}) or {}
        cmd = build.get("command", "")
        workdir = ctx.repo_dir / build.get("workdir", ".")
        if not workdir.exists():
            workdir = ctx.repo_dir
        if not cmd:
            log("[build] 空命令，跳过")
            return
        log(f"[build] {cmd}  (cwd={workdir})")
        rc = exec_sync(cmd, cwd=workdir)
        if rc != 0:
            raise RuntimeError(f"构建命令失败 (rc={rc})")

    @staticmethod
    def _git(cmd: str, log, cancel: threading.Event, cwd: Optional[Path] = None) -> int:
        from .executor import LocalExecutor
        return LocalExecutor().run(f"git {cmd}", cwd or Path.cwd(), os.environ,
                                   lambda s, l: log(l), cancel)

    @staticmethod
    def _commit(repo: Path) -> Optional[str]:
        if not repo.exists():
            return None
        try:
            out = subprocess_check(repo)
            return out.strip()
        except Exception:
            return None


def subprocess_check(repo: Path) -> str:
    import subprocess
    r = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(repo),
                       capture_output=True, text=True, check=True)
    return r.stdout


class _CtxAdapter:
    """把 runner 的 Ctx 适配成 deployers.DeployCtx 协议。"""

    def __init__(self, ctx: Any, log, exec_sync) -> None:
        self.service = ctx.service
        self.repo_dir = ctx.repo_dir
        self.version_dir = ctx.version_dir
        self.env = ctx.env
        self._log = log
        self._exec = exec_sync

    def log(self, line: str) -> None:
        self._log(line)

    def exec(self, cmd: str, cwd: Optional[Path] = None) -> int:
        return self._exec(cmd, cwd)


runner = Runner()
