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


# 出网不稳时让 git 自己断：连续 30 秒低于 1KB/s 即中止，避免挂几分钟
GIT_NET_OPTS = "-c http.lowSpeedLimit=1000 -c http.lowSpeedTime=30"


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

    async def trigger(self, service: dict[str, Any], trigger: str,
                      branch: Optional[str] = None) -> str:
        if self.busy:
            raise BusyError(f"已有发布进行中（{self._current_id}），请等待结束后再触发")
        deploy_id = uuid.uuid4().hex[:12]
        self._current_id = deploy_id  # 立即置忙，避免任务调度间隙被重复触发
        asyncio.create_task(self._run(deploy_id, service, trigger, branch))
        return deploy_id

    async def _run(self, deploy_id: str, service: dict[str, Any], trigger: str,
                   branch: Optional[str] = None) -> None:
        await self._lock.acquire()
        self._current_id = deploy_id
        cancel = threading.Event()
        self._cancels[deploy_id] = cancel
        logf = db.log_path(deploy_id).open("a", encoding="utf-8")
        started = time.time()
        # 发布时选择的分支优先，缺省回落到配置里的 git.branch
        use_branch = (branch or (service.get("git") or {}).get("branch") or "main").strip()
        db.create_deploy(deploy_id, service["name"], trigger, use_branch)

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
            branch=use_branch,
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
        mirror = git.get("mirror_url")
        branch = getattr(ctx, "branch", None) or git.get("branch", "main")
        if not url:
            log("[checkout] 未配置 git.url，跳过拉取")
            ctx.repo_dir.mkdir(parents=True, exist_ok=True)
            return
        repo = ctx.repo_dir
        log(f"[checkout] 使用分支 {branch}")

        # 拉取前先确认远端存在该分支，不存在立即终止，不进入 clone/build
        if not self._remote_has_branch(url, branch, log, cancel):
            raise RuntimeError(f"远端不存在分支 {branch}，发布已终止")

        if not repo.exists():
            log(f"[checkout] clone {url} (branch {branch}) -> {repo}")
            rc = self._git_retry(f"clone --depth 1 -b {branch} {url} {repo}", log, cancel)
            if rc != 0 and mirror:
                log(f"[checkout] 主源不可达，改用镜像 {mirror}")
                rc = self._git_retry(f"clone --depth 1 -b {branch} {mirror} {repo}", log, cancel)
                if rc == 0:
                    log("[checkout] 镜像 clone 成功，请确认镜像已同步到最新提交")
            if rc != 0:
                raise RuntimeError(f"clone 失败：网络不可达或仓库不可访问（分支 {branch}）")
        else:
            log(f"[checkout] 已存在仓库，fetch + reset --hard (branch {branch})")
            rc = self._git_retry(f"fetch origin {branch}", log, cancel, cwd=repo)
            if rc != 0 and mirror:
                log(f"[checkout] 主源不可达，改用镜像 {mirror}（提交可能落后于主源）")
                rc = self._git_retry(f"fetch {mirror} {branch}", log, cancel, cwd=repo)
                if rc == 0:
                    log("[checkout] 已从镜像拉取，请确认镜像同步状态")
            if rc != 0:
                raise RuntimeError(f"拉取分支 {branch} 失败：网络不可达或仓库不可访问（详见上方 git 输出）")
            # 浅克隆/单分支克隆下没有 origin/<branch> 引用，直接落到 FETCH_HEAD
            rc = self._git("reset --hard FETCH_HEAD", log, cancel, cwd=repo)
            if rc == 0:
                self._git("clean -fdx -e .git", log, cancel, cwd=repo)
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
    def _remote_has_branch(url: str, branch: str, log, cancel: threading.Event) -> bool:
        """git ls-remote 查远端分支，返回 False 表示远端没有这个分支。"""
        from .executor import LocalExecutor
        seen: list[str] = []

        def capture(stream: str, line: str) -> None:
            seen.append(line)

        cmd = f"git {GIT_NET_OPTS} ls-remote --heads {url} refs/heads/{branch}"
        try:
            rc = LocalExecutor().run(cmd, Path.cwd(), os.environ, capture, cancel)
        except Exception as exc:  # 网络/认证问题不当成分支不存在
            log(f"[checkout] 分支预检异常：{exc}")
            return True
        if rc != 0:
            log("[checkout] 分支预检失败（仓库不可访问或需要认证），交由 clone/fetch 报错")
            return True
        exists = any(f"refs/heads/{branch}" in line for line in seen)
        if not exists:
            log(f"[checkout] 远端分支列表里没有 {branch}")
        return exists

    @staticmethod
    def _git(cmd: str, log, cancel: threading.Event, cwd: Optional[Path] = None) -> int:
        from .executor import LocalExecutor
        return LocalExecutor().run(f"git {GIT_NET_OPTS} {cmd}", cwd or Path.cwd(), os.environ,
                                   lambda s, l: log(l), cancel)

    def _git_retry(self, cmd: str, log, cancel: threading.Event,
                   cwd: Optional[Path] = None, attempts: int = 2) -> int:
        """网络类 git 操作失败后重试一次，出网抖动时不至于让整次发布作废。"""
        rc = self._git(cmd, log, cancel, cwd=cwd)
        n = 1
        while rc != 0 and n < attempts and not cancel.is_set():
            n += 1
            log(f"[checkout] git {cmd.split()[0]} 失败，3 秒后第 {n} 次尝试")
            time.sleep(3)
            rc = self._git(cmd, log, cancel, cwd=cwd)
        return rc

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
