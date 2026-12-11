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

from . import db, events, notify
from .cleanup import prune_logs, rotate_dirs
from .deployers import DISPATCH, PREFLIGHT, ROLLBACK, wait_health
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
            # 跨阶段传递：deploy 阶段登记回滚所需信息，healthcheck 失败时消费
            state={},
        )
        status = "success"
        commit: Optional[str] = None
        error: Optional[str] = None

        try:
            # 1) checkout
            await self._stage(deploy_id, "checkout", log, lambda: self._checkout(service, ctx, log, cancel))
            commit = self._commit(ctx.repo_dir)
            prev = db.last_success_commit(service["name"], deploy_id)
            if prev and commit and prev == commit:
                log(f"[checkout] 注意：本次提交 {commit[:8]} 与上次成功发布相同，代码没有更新"
                    "（确认改动是否已推到平台配置的远端）")
            await events.publish(deploy_id, "commit", commit or "")

            # 2) preflight：先确认目标目录可写、单元存在、磁盘够，避免构建完才发现权限问题
            pre_fn = PREFLIGHT.get(service["deploy_type"])
            if pre_fn:
                await self._publish_step(deploy_id, "preflight", "running", db.now_iso(), None, "")
                ok, msg = await asyncio.to_thread(pre_fn, _CtxAdapter(ctx, log, exec_sync))
                db.add_step(deploy_id, "preflight", "success" if ok else "failed",
                            db.now_iso(), db.now_iso(), msg)
                await self._publish_step(deploy_id, "preflight", "success" if ok else "failed",
                                         None, db.now_iso(), msg)
                if not ok:
                    raise RuntimeError(f"发布前检查未通过：{msg}")
                log(f"[preflight] {msg}")

            # 3) build
            build = service.get("build", {}) or {}
            if not build.get("skip", False):
                await self._stage(deploy_id, "build", log,
                                  lambda: self._build(service, ctx, log, exec_sync, cancel))
            else:
                log("[build] 已配置 skip，跳过构建")

            # 4) deploy
            deploy_fn = DISPATCH[service["deploy_type"]]
            await self._publish_step(deploy_id, "deploy", "running", db.now_iso(), None, "")
            ok, msg = await asyncio.to_thread(deploy_fn, _CtxAdapter(ctx, log, exec_sync))
            db.add_step(deploy_id, "deploy", "success" if ok else "failed",
                        db.now_iso(), db.now_iso(), msg)
            await self._publish_step(deploy_id, "deploy", "success" if ok else "failed",
                                     None, db.now_iso(), msg)
            if not ok:
                raise RuntimeError(msg)
            log(f"[deploy] {msg}")

            # 5) healthcheck（失败则回滚上一版）
            await self._publish_step(deploy_id, "healthcheck", "running", db.now_iso(), None, "")
            ok, msg = await asyncio.to_thread(wait_health, _CtxAdapter(ctx, log, exec_sync))
            db.add_step(deploy_id, "healthcheck", "success" if ok else "failed",
                         db.now_iso(), db.now_iso(), msg)
            await self._publish_step(deploy_id, "healthcheck", "success" if ok else "failed",
                                     None, db.now_iso(), msg)
            if not ok:
                rollback_fn = ROLLBACK.get(service["deploy_type"])
                if rollback_fn and ctx.state.get("rollback"):
                    log(f"[rollback] 健康检查未通过（{msg}），开始回滚上一版本")
                    await self._publish_step(deploy_id, "rollback", "running",
                                             db.now_iso(), None, "")
                    rb_ok, rb_msg = await asyncio.to_thread(
                        rollback_fn, _CtxAdapter(ctx, log, exec_sync))
                    db.add_step(deploy_id, "rollback", "success" if rb_ok else "failed",
                                db.now_iso(), db.now_iso(), rb_msg)
                    await self._publish_step(deploy_id, "rollback",
                                             "success" if rb_ok else "failed",
                                             None, db.now_iso(), rb_msg)
                    raise RuntimeError(f"{msg}；{rb_msg}")
                raise RuntimeError(msg)

            # 6) cleanup 轮转
            keep = int(service.get("keep_count", 3))
            if service["deploy_type"] in ("jar", "static"):
                rotate_dirs(settings.releases_dir / service["name"], keep, log)
            log_removed = prune_logs(settings.data_dir / "logs",
                                     int(getattr(settings, "log_keep_days", 14)),
                                     int(getattr(settings, "log_keep_min", 50)), log)
            if log_removed:
                log(f"[cleanup] 清理过期发布日志 {log_removed} 份")
            db.add_step(deploy_id, "cleanup", "success", db.now_iso(), db.now_iso(),
                        f"保留最近 {keep} 份")
            await self._publish_step(deploy_id, "cleanup", "success", None, db.now_iso(),
                                     f"保留最近 {keep} 份")

        except Exception as exc:
            status = "failed"
            error = str(exc)
            log(f"[error] {error}")
        finally:
            duration = int((time.time() - started) * 1000)
            db.finish_deploy(deploy_id, status, commit, duration, error)
            # 通知放在收尾前发：日志已落盘，推送失败也只影响这一行提示
            if notify.should_send(status):
                notify.send({
                    "event": "deployed",
                    "service": service["name"],
                    "deploy_id": deploy_id,
                    "status": status,
                    "branch": use_branch,
                    "commit": commit,
                    "duration_ms": duration,
                    "error": error,
                }, log)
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
        # 先落一行 running，接口快照里就能看到阶段在跑，不至于整段显示“排队中”
        db.add_step(deploy_id, name, "running", started, None, "")
        await self._publish_step(deploy_id, name, "running", started, None, "")
        try:
            await asyncio.to_thread(fn)
            finished = db.now_iso()
            db.add_step(deploy_id, name, "success", started, finished, "")
            log(f"===== 阶段 {name} 成功 =====")
            await self._publish_step(deploy_id, name, "success", started, finished, "")
        except Exception as exc:
            finished = db.now_iso()
            db.add_step(deploy_id, name, "failed", started, finished, str(exc))
            log(f"===== 阶段 {name} 失败: {exc} =====")
            await self._publish_step(deploy_id, name, "failed", started, finished, str(exc))
            raise

    @staticmethod
    async def _publish_step(deploy_id: str, name: str, status: str,
                            started_at: Optional[str], finished_at: Optional[str],
                            summary: str) -> None:
        await events.publish(deploy_id, "step", {
            "name": name, "status": status, "started_at": started_at,
            "finished_at": finished_at, "summary": summary,
        })

    # ---- 各阶段实现（同步，在线程里跑） ----

    def _checkout(self, service: dict, ctx: SimpleNamespace, log,
                  cancel: threading.Event) -> None:
        """每次发布都从远端拉最新提交，工作区只作为缓存；拉不到或与远端不一致即失败。"""
        git = service.get("git", {}) or {}
        url = git.get("url")
        # 镜像只在配置里显式开启时使用，默认关闭，避免静默构建旧代码
        mirror = git.get("mirror_url") if git.get("allow_mirror_fallback") else None
        branch = getattr(ctx, "branch", None) or git.get("branch", "main")
        if not url:
            log("[checkout] 未配置 git.url，跳过拉取")
            ctx.repo_dir.mkdir(parents=True, exist_ok=True)
            return
        repo = ctx.repo_dir
        log(f"[checkout] 远端 {url} 分支 {branch}")

        # 先问远端最新提交，作为本次发布的唯一依据
        state, remote_sha = self._remote_probe(url, branch, log, cancel)
        if state == "nobranch":
            raise RuntimeError(f"远端不存在分支 {branch}，发布已终止")
        if state == "ok" and remote_sha:
            log(f"[checkout] 远端最新提交 {remote_sha[:8]}")
        else:
            log("[checkout] 无法预读远端提交（网络不可达），仍尝试 fetch，失败即中止")

        if not repo.exists():
            log(f"[checkout] 首次拉取，clone {url} (branch {branch}) -> {repo}")
            rc = self._git_retry(f"clone --depth 1 -b {branch} {url} {repo}", log, cancel)
            if rc != 0 and mirror:
                log(f"[checkout] 主源不可达，改用镜像 {mirror}")
                rc = self._git_retry(f"clone --depth 1 -b {branch} {mirror} {repo}", log, cancel)
            if rc != 0:
                raise RuntimeError(f"clone 失败：网络不可达或仓库不可访问（分支 {branch}）")
        else:
            log("[checkout] 工作区仅作为缓存，fetch 后强制对齐远端")
            rc = self._git_retry(f"fetch --depth 1 origin {branch}", log, cancel, cwd=repo)
            if rc != 0 and mirror:
                log(f"[checkout] 主源不可达，改用镜像 {mirror}")
                rc = self._git_retry(f"fetch --depth 1 {mirror} {branch}", log, cancel, cwd=repo)
            if rc != 0:
                raise RuntimeError(f"拉取分支 {branch} 失败：网络不可达或仓库不可访问（详见上方 git 输出）")
            rc = self._git("reset --hard FETCH_HEAD", log, cancel, cwd=repo)
            if rc == 0:
                self._git("clean -fdx -e .git", log, cancel, cwd=repo)
            if rc != 0:
                raise RuntimeError(f"git checkout 失败 (rc={rc})")

        actual = self._commit(repo)
        log(f"[checkout] 当前工作区提交 {actual[:8] if actual else '未知'}")
        if state == "ok" and remote_sha and actual and actual != remote_sha:
            raise RuntimeError(
                f"拉取后提交 {actual[:8]} 与远端最新 {remote_sha[:8]} 不一致，已中止（禁止用旧代码发布）")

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
    def _remote_probe(url: str, branch: str, log, cancel: threading.Event):
        """返回 (状态, 提交号)。状态：ok=读到远端提交；nobranch=远端没有该分支；error=网络不可达。"""
        from .executor import LocalExecutor
        seen: list[str] = []

        def capture(stream: str, line: str) -> None:
            seen.append(line)

        cmd = f"git {GIT_NET_OPTS} ls-remote --heads {url} refs/heads/{branch}"
        try:
            rc = LocalExecutor().run(cmd, Path.cwd(), os.environ, capture, cancel)
        except Exception as exc:  # 网络/认证问题不当成分支不存在
            log(f"[checkout] 远端提交预读异常：{exc}")
            return "error", None
        if rc != 0:
            log("[checkout] 远端提交预读失败（仓库不可访问或需要认证）")
            return "error", None
        for line in seen:
            parts = line.split()
            if len(parts) >= 2 and parts[1].endswith(f"refs/heads/{branch}"):
                return "ok", parts[0]
        log(f"[checkout] 远端分支列表里没有 {branch}")
        return "nobranch", None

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
        self.state = getattr(ctx, "state", {})
        self._log = log
        self._exec = exec_sync

    def log(self, line: str) -> None:
        self._log(line)

    def exec(self, cmd: str, cwd: Optional[Path] = None) -> int:
        return self._exec(cmd, cwd)


runner = Runner()
