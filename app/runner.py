"""发布编排：checkout → preflight → build → deploy → healthcheck → cleanup。

并发模型：单 worker 串行执行，新任务先入队（status=queued），不再直接拒绝。
回滚是另一条路径（mode=rollback）：跳过 checkout/build，直接把历史上某个版本落回去。
"""
from __future__ import annotations

import asyncio
import os
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import httpx

from . import auth, build_cache, db, events, notify, pipeline
from .cleanup import prune_logs, rotate_dirs
from .deployers import DISPATCH, PREFLIGHT, ROLLBACK, rollback_to_release, wait_health
from .executor import build_executor
from .settings import settings


class BusyError(Exception):
    """历史遗留异常类型：队列化之后不再由 trigger 抛出，保留给旧调用方 import。"""


class QueueFullError(Exception):
    pass


# 出网不稳时让 git 自己断：连续 30 秒低于 1KB/s 即中止，避免挂几分钟
GIT_NET_OPTS = "-c http.lowSpeedLimit=1000 -c http.lowSpeedTime=30"
# git 操作本身也加硬超时：大仓库首次 clone 要给足时间，但不能无限等
GIT_TIMEOUT = 600.0


class Runner:
    def __init__(self) -> None:
        self._queue: list[dict[str, Any]] = []
        self._queued: dict[str, dict[str, Any]] = {}
        self._running: dict[str, dict[str, Any]] = {}
        self._cancels: dict[str, threading.Event] = {}
        self._wake = asyncio.Event()
        self._worker: Optional[asyncio.Task] = None

    # ---------------- 队列 ----------------

    @property
    def max_parallel(self) -> int:
        """并发上限：默认 1（老行为），配置 max_parallel 后按不同服务并行。"""
        return max(1, int(getattr(settings, "max_parallel", 1) or 1))

    @property
    def running(self) -> list[dict[str, Any]]:
        return [
            {"deploy_id": item["deploy_id"], "service": item["service"]["name"],
             "branch": item["branch"], "started_at": item.get("started_at"),
             "weight": self.service_weight(item["service"])}
            for item in self._running.values()
        ]

    @property
    def busy(self) -> bool:
        return bool(self._running)

    @property
    def current_id(self) -> Optional[str]:
        for deploy_id in self._running:
            return deploy_id
        return None

    @property
    def queue_len(self) -> int:
        return len(self._queue)

    @property
    def queue_max(self) -> int:
        return max(1, int(getattr(settings, "queue_max", 20) or 20))

    def snapshot(self) -> list[dict[str, Any]]:
        now = time.time()
        out = []
        for idx, item in enumerate(self._queue, start=1):
            out.append({
                "deploy_id": item["deploy_id"],
                "service": item["service"]["name"],
                "branch": item["branch"],
                "trigger": item["trigger"],
                "actor": item.get("actor") or "",
                "position": idx,
                "waited_sec": int(now - item.get("enqueued_at", now)),
            })
        return out

    def start(self) -> None:
        """启动常驻 worker；在 event loop 里调用一次即可，重复调用无副作用。"""
        if self._worker is None or self._worker.done():
            self._worker = asyncio.create_task(self._loop())

    async def _loop(self) -> None:
        while True:
            if not self._queue:
                self._wake.clear()
                await self._wake.wait()
                continue
            # 能并发时一次派发多个；同一服务同一时间只跑一个（共用 workspace 目录）
            dispatched = False
            while self._queue and self._used_slots() < self.max_parallel:
                idx = self._next_index()
                if idx is None:
                    break
                item = self._queue.pop(idx)
                self._queued.pop(item["deploy_id"], None)
                if item.get("cancelled"):
                    continue
                item["started_at"] = time.time()
                self._running[item["deploy_id"]] = item
                dispatched = True
                asyncio.create_task(self._run_one(item))
            if dispatched:
                continue
            # 没得派（都在等同一个服务，或已满）就等一个任务结束
            self._wake.clear()
            await self._wake.wait()

    def service_weight(self, service: dict[str, Any]) -> int:
        """服务占几个并发槽位：默认 1；重构建（Maven/npm）可配 2，独占服务可配到上限。

        值会被夹在 [1, max_parallel] 里——配得比上限还大也不会永远排不上。
        """
        raw = service.get("weight", 1)
        try:
            weight = int(raw)
        except (TypeError, ValueError):
            weight = 1
        return max(1, min(weight, self.max_parallel))

    def _used_slots(self) -> int:
        return sum(self.service_weight(item["service"]) for item in self._running.values())

    def _next_index(self) -> Optional[int]:
        """挑第一个可以开跑的任务：服务当前没在跑，且剩余槽位够它用。"""
        busy_services = {item["service"]["name"] for item in self._running.values()}
        used = self._used_slots()
        for idx, item in enumerate(self._queue):
            if item.get("cancelled"):
                return idx
            if item["service"]["name"] in busy_services:
                continue
            if used + self.service_weight(item["service"]) <= self.max_parallel:
                return idx
        return None

    async def _run_one(self, item: dict[str, Any]) -> None:
        try:
            await self._execute(item)
        except Exception as exc:  # worker 不能死：出问题时落库并继续消费
            db.finish_deploy(item["deploy_id"], "failed", None, 0, f"内部错误：{exc}")
            self._cancels.pop(item["deploy_id"], None)
            self._running.pop(item["deploy_id"], None)
        finally:
            # 腾出并发位，立刻回到调度循环，让队列里能跑的服务接着上
            self._running.pop(item["deploy_id"], None)
            self._wake.set()

    def _running_commit(self, deploy_id: str) -> str:
        row = db.get_deploy(deploy_id)
        return (row or {}).get("commit") or ""

    def _identity(self, service: dict, branch: str, commit: str) -> str:
        return f"{service['name']}|{branch}|{commit}"

    async def trigger(self, service: dict[str, Any], trigger: str,
                      branch: Optional[str] = None, actor: str = "",
                      commit: str = "", mode: str = "deploy",
                      parent_id: Optional[str] = None) -> dict[str, Any]:
        """入队并立即返回，不阻塞请求。"""
        self.start()
        use_branch = (branch or (service.get("git") or {}).get("branch") or "main").strip()

        # 同服务、同分支、同 commit 只排一次（commit 为空时不做去重）
        for item in self._queue:
            if (item["service"]["name"] == service["name"]
                    and item["branch"] == use_branch
                    and commit and item.get("commit") == commit):
                return {"deploy_id": item["deploy_id"], "duplicate": True,
                        "position": self._queue.index(item) + 1, "branch": use_branch,
                        "ahead": self._queue.index(item) + len(self._running)}
        if commit and self._running:
            for run_id, item in self._running.items():
                if item["service"]["name"] != service["name"] or item["branch"] != use_branch:
                    continue
                if self._running_commit(run_id) == commit:
                    return {"deploy_id": run_id, "duplicate": True,
                            "position": self.queue_len + 1, "branch": use_branch}

        if len(self._queue) >= self.queue_max:
            raise QueueFullError(f"队列已满（{self.queue_max} 个等待），请等前面的发布结束")

        deploy_id = uuid.uuid4().hex[:12]
        db.create_deploy(deploy_id, service["name"], trigger, use_branch,
                         status="queued", actor=actor, mode=mode, parent_id=parent_id,
                         commit=commit or None)
        item = {
            "deploy_id": deploy_id,
            "service": service,
            "trigger": trigger,
            "branch": use_branch,
            "actor": actor,
            "commit": commit,
            "mode": mode,
            "parent_id": parent_id,
            "enqueued_at": time.time(),
            "cancelled": False,
        }
        self._queue.append(item)
        self._queued[deploy_id] = item
        self._wake.set()
        # ahead = 队列里排在自己前面的 + 正在跑的任务（并发时可能有多个）
        ahead = max(0, len(self._queue) - 1 + len(self._running))
        return {"deploy_id": deploy_id, "duplicate": False,
                "position": len(self._queue), "ahead": ahead, "branch": use_branch}

    def cancel(self, deploy_id: str) -> bool:
        # 1) 排队中的：直接摘掉
        item = self._queued.get(deploy_id)
        if item is not None:
            item["cancelled"] = True
            try:
                self._queue.remove(item)
            except ValueError:
                pass
            self._queued.pop(deploy_id, None)
            db.finish_deploy(deploy_id, "cancelled", None, 0, "排队中被取消")
            return True
        # 2) 运行中的：置中断事件，由各阶段自行退出
        ev = self._cancels.get(deploy_id)
        if ev is None:
            return False
        ev.set()
        return True

    # ---------------- 执行 ----------------

    async def _execute(self, item: dict[str, Any]) -> None:
        deploy_id = item["deploy_id"]
        service = item["service"]
        trigger = item["trigger"]
        mode = item.get("mode") or "deploy"
        db.set_running(deploy_id)

        cancel = threading.Event()
        self._cancels[deploy_id] = cancel
        logf = db.log_path(deploy_id).open("a", encoding="utf-8")
        started = time.time()
        use_branch = item["branch"]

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

        log(f"===== 任务开始：{service['name']} · {trigger}"
            + (f" · 操作人 {item['actor']}" if item.get("actor") else "")
            + (f" · 模式 {mode}" if mode != "deploy" else "") + " =====")

        # 单条命令的硬上限（默认 30 分钟）：mvn/npm 卡住时不能把唯一的 worker 永久占住
        cmd_timeout = float((service.get("build") or {}).get("timeout_sec") or 1800)

        def exec_sync(cmd: str, cwd: Optional[Path] = None,
                      timeout: Optional[float] = None) -> int:
            executor = build_executor(service)
            env = {**(service.get("env", {}) or {})}
            return executor.run(cmd, cwd or ctx.repo_dir, env, on_line, cancel,
                                timeout=float(timeout or cmd_timeout))

        from types import SimpleNamespace

        ctx = SimpleNamespace(
            service=service,
            branch=use_branch,
            repo_dir=settings.workspace_dir / service["name"],
            # 带上发布号后缀：同秒两次发布（静态跳过构建时很容易撞）不能写进同一个目录，
            # 否则原子切换和版本列表都会错乱
            version_dir=settings.releases_dir / service["name"] / (
                datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S") + "-" + deploy_id[:4]),
            env=dict(service.get("env", {}) or {}),
            state={},
        )
        status = "success"
        commit: Optional[str] = None
        error: Optional[str] = None

        try:
            if mode == "rollback":
                commit = await self._run_rollback(deploy_id, service, ctx, item, log,
                                                   exec_sync, cancel)
            else:
                commit = await self._run_deploy(deploy_id, service, ctx, log, exec_sync, cancel)

            # cleanup 轮转（回滚也清理，避免残留 .pre-rollback 越积越多）
            keep = int(ctx.state.get("keep_count") or service.get("keep_count", 3))
            if service["deploy_type"] in ("jar", "static"):
                rotate_dirs(settings.releases_dir / service["name"], keep, log)
            active_names = {s["name"] for s in settings.services}
            build_cache.prune(settings.workspace_dir / ".cache", active_names, log)
            log_removed = prune_logs(settings.data_dir / "logs",
                                     int(getattr(settings, "log_keep_days", 14)),
                                     int(getattr(settings, "log_keep_min", 50)), log)
            if log_removed:
                log(f"[cleanup] 清理过期发布日志 {log_removed} 份")
            db.prune_audit(int(getattr(settings, "audit_keep_days", 90) or 90),
                           int(getattr(settings, "audit_keep_min", 2000) or 2000))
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
            if cancel.is_set() and status == "success":
                status = "cancelled"
                error = error or "已被手动取消"
            db.finish_deploy(deploy_id, status, commit, duration, error)
            # 先推终止事件、腾出 worker，再去发通知：httpx 是同步调用，几个渠道都超时的话
            # 最多能拖十几秒，不能让排队的任务陪着等。通知结果只追加到日志里。
            await events.publish(deploy_id, "done" if status == "success" else "failed",
                                 {"status": status, "commit": commit, "error": error})
            closed = True
            logf.close()
            self._cancels.pop(deploy_id, None)

            log_file = db.log_path(deploy_id)

            def append_log(line: str) -> None:
                try:
                    with log_file.open("a", encoding="utf-8") as fh:
                        fh.write(line.rstrip() + "\n")
                except OSError:
                    pass

            try:
                await asyncio.to_thread(notify.send_all, {
                    "event": "deployed",
                    "service": service["name"],
                    "deploy_id": deploy_id,
                    "status": status,
                    "branch": use_branch,
                    "commit": commit,
                    "duration_ms": duration,
                    "error": error,
                    "actor": item.get("actor") or "",
                    "mode": mode,
                }, append_log)
            except Exception as exc:  # 通知模块自身出问题也不能影响发布结论
                append_log(f"[notify] 通知异常，已忽略: {exc}")

            # 流水线里的「结果通知」节点：按节点自己的时机判定，失败也要发
            for node_params in ctx.state.get("notify_nodes") or []:
                on = str(node_params.get("on") or "always")
                if not notify_wanted(on, status):
                    append_log(f"[notify] 节点「结果通知」按配置跳过（时机 {on}，结果 {status}）")
                    continue
                try:
                    sent = await asyncio.to_thread(notify.send_all, {
                        "event": "node.notify",
                        "service": service["name"],
                        "deploy_id": deploy_id,
                        "status": status,
                        "branch": use_branch,
                        "commit": commit,
                        "duration_ms": duration,
                        "error": error,
                        "actor": item.get("actor") or "",
                        "mode": mode,
                        "note": node_params.get("note") or "",
                    }, append_log)
                    append_log(f"[notify] 节点「结果通知」推送完成，成功 {sent} 条渠道")
                except Exception as exc:
                    append_log(f"[notify] 结果通知节点异常，已忽略: {exc}")

    async def _run_deploy(self, deploy_id: str, service: dict, ctx, log, exec_sync,
                          cancel: threading.Event) -> Optional[str]:
        """按服务的流水线节点逐段执行；没有配置节点时走按部署形态生成的默认链。"""
        try:
            stages = pipeline.normalize_stages(service)
        except pipeline.PipelineError as exc:
            raise RuntimeError(f"流水线配置不合法，发布已终止：{exc}") from exc

        log(f"[pipeline] 本次流水线 {len(stages)} 个节点："
            + " → ".join(pipeline.NODE_CATALOG[s['type']].label for s in stages))
        for stage in stages:
            handler = STAGE_HANDLERS.get(stage["type"])
            if handler is None:
                raise RuntimeError(f"节点 {stage['type']} 没有执行器")
            await getattr(self, handler)(deploy_id, service, stage, ctx, log, exec_sync, cancel)

        db.set_artifact(deploy_id, ctx.state.get("artifact") or ctx.version_dir.name)
        return ctx.state.get("commit")

    # ---- 节点执行器（全部复用既有原子动作） ----

    async def _h_checkout(self, deploy_id: str, service: dict, stage: dict, ctx, log,
                          exec_sync, cancel: threading.Event) -> None:
        branch = str(stage["params"].get("branch") or "").strip()
        if branch:
            ctx.branch = branch
        await self._stage(deploy_id, "checkout", log,
                          lambda: self._checkout(service, ctx, log, cancel))
        commit = self._commit(ctx.repo_dir)
        ctx.state["commit"] = commit
        prev = db.last_success_commit(service["name"], deploy_id)
        if prev and commit and prev == commit:
            log(f"[checkout] 注意：本次提交 {commit[:8]} 与上次成功发布相同，代码没有更新"
                "（确认改动是否已推到平台配置的远端）")
        await events.publish(deploy_id, "commit", commit or "")

    async def _h_preflight(self, deploy_id: str, service: dict, stage: dict, ctx, log,
                           exec_sync, cancel: threading.Event) -> None:
        await self._preflight(deploy_id, service, ctx, log, exec_sync)

    async def _h_build(self, deploy_id: str, service: dict, stage: dict, ctx, log,
                       exec_sync, cancel: threading.Event) -> None:
        svc = pipeline.apply_stage(getattr(ctx, "service", None) or service, stage)
        build = svc.get("build") or {}
        label = pipeline.NODE_CATALOG[stage["type"]].label
        if build.get("skip") or not str(build.get("command") or "").strip():
            log(f"[build] 「{label}」不产生构建命令，跳过")
            return
        await self._stage(deploy_id, "build", log,
                          lambda: self._build(svc, ctx, log, exec_sync, cancel))

    async def _h_deploy(self, deploy_id: str, service: dict, stage: dict, ctx, log,
                        exec_sync, cancel: threading.Event) -> None:
        svc = pipeline.apply_stage(getattr(ctx, "service", None) or service, stage)
        ctx.service = svc
        await self._deploy_stage(deploy_id, svc, ctx, log, exec_sync)

    async def _h_health(self, deploy_id: str, service: dict, stage: dict, ctx, log,
                        exec_sync, cancel: threading.Event) -> None:
        svc = pipeline.apply_stage(getattr(ctx, "service", None) or service, stage)
        ctx.service = svc
        await self._health_stage(deploy_id, svc, ctx, log, exec_sync)

    async def _h_rotate(self, deploy_id: str, service: dict, stage: dict, ctx, log,
                        exec_sync, cancel: threading.Event) -> None:
        keep = int(stage["params"].get("keep_count") or 0)
        if keep:
            ctx.state["keep_count"] = keep
        log(f"[cleanup] 历史产物保留 {keep or service.get('keep_count', 3)} 份，"
            "在当前任务收尾时轮转")

    async def _h_http(self, deploy_id: str, service: dict, stage: dict, ctx, log,
                      exec_sync, cancel: threading.Event) -> None:
        await self._publish_step(deploy_id, "healthcheck", "running", db.now_iso(), None, "")
        ok, msg = await asyncio.to_thread(http_check, stage["params"], log)
        db.add_step(deploy_id, "healthcheck", "success" if ok else "failed",
                    db.now_iso(), db.now_iso(), msg)
        await self._publish_step(deploy_id, "healthcheck", "success" if ok else "failed",
                                 None, db.now_iso(), msg)
        if ok:
            log(f"[check] {msg}")
            return
        await self._rollback_after_failure(deploy_id, service, ctx, log, exec_sync, msg)

    async def _h_notify(self, deploy_id: str, service: dict, stage: dict, ctx, log,
                        exec_sync, cancel: threading.Event) -> None:
        # 结果通知不在这里发：发布失败时流水线已经终止，节点求值不到最终结果。
        # 先登记，等到任务收尾（成功/失败已确定）再按通知时机投递。
        nodes = ctx.state.setdefault("notify_nodes", [])
        nodes.append(dict(stage["params"]))
        on = {"always": "不论成功失败", "success": "仅成功", "failure": "仅失败"}.get(
            str(stage["params"].get("on") or "always"), "不论成功失败")
        log(f"[notify] 已登记结果通知（{on}），在本次任务收尾时推送")

    async def _run_rollback(self, deploy_id: str, service: dict, ctx, item: dict,
                            log, exec_sync, cancel: threading.Event) -> Optional[str]:
        target_id = item.get("parent_id")
        target = db.get_deploy(target_id) if target_id else None
        if not target:
            raise RuntimeError(f"回滚目标记录不存在：{target_id}")
        release = (target.get("artifact") or "").strip()
        if not release:
            raise RuntimeError(f"目标版本 {target_id} 没有产物标识（旧记录不支持回滚）")
        if service["deploy_type"] in ("jar", "static"):
            release_dir = (settings.releases_dir / service["name"] / release).resolve()
            root = (settings.releases_dir / service["name"]).resolve()
            if root not in release_dir.parents and release_dir != root:
                raise RuntimeError(f"回滚目标路径不在版本目录内：{release_dir}")
            if not release_dir.exists():
                raise RuntimeError(f"版本目录已被轮转清理：{release_dir}")
            ctx.state["rollback_target"] = {"release_dir": str(release_dir),
                                            "commit": target.get("commit") or "",
                                            "deploy_id": target_id}
            ctx.version_dir = release_dir
        else:
            ctx.state["rollback_target"] = {"image": release,
                                            "commit": target.get("commit") or "",
                                            "deploy_id": target_id}

        log(f"[rollback] 目标版本 {release}（提交 {str(target.get('commit') or '')[:8]}，"
            f"发布于 {target.get('started_at') or ''}）")

        await self._preflight(deploy_id, service, ctx, log, exec_sync)

        # 回滚落包：不走 build，直接还原历史产物
        await self._publish_step(deploy_id, "deploy", "running", db.now_iso(), None, "")
        ok, msg = await asyncio.to_thread(rollback_to_release, _CtxAdapter(ctx, log, exec_sync))
        db.add_step(deploy_id, "deploy", "success" if ok else "failed",
                    db.now_iso(), db.now_iso(), msg)
        await self._publish_step(deploy_id, "deploy", "success" if ok else "failed",
                                 None, db.now_iso(), msg)
        if not ok:
            raise RuntimeError(msg)
        log(f"[deploy] {msg}")

        await self._health_stage(deploy_id, service, ctx, log, exec_sync)
        db.set_artifact(deploy_id, release)
        return target.get("commit")

    # ---- 阶段封装 ----

    async def _preflight(self, deploy_id: str, service: dict, ctx, log, exec_sync) -> None:
        pre_fn = PREFLIGHT.get(service["deploy_type"])
        if not pre_fn:
            return
        await self._publish_step(deploy_id, "preflight", "running", db.now_iso(), None, "")
        ok, msg = await asyncio.to_thread(pre_fn, _CtxAdapter(ctx, log, exec_sync))
        db.add_step(deploy_id, "preflight", "success" if ok else "failed",
                    db.now_iso(), db.now_iso(), msg)
        await self._publish_step(deploy_id, "preflight", "success" if ok else "failed",
                                 None, db.now_iso(), msg)
        if not ok:
            raise RuntimeError(f"发布前检查未通过：{msg}")
        log(f"[preflight] {msg}")

    async def _deploy_stage(self, deploy_id: str, service: dict, ctx, log, exec_sync) -> None:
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

    async def _health_stage(self, deploy_id: str, service: dict, ctx, log, exec_sync) -> None:
        await self._publish_step(deploy_id, "healthcheck", "running", db.now_iso(), None, "")
        ok, msg = await asyncio.to_thread(wait_health, _CtxAdapter(ctx, log, exec_sync))
        db.add_step(deploy_id, "healthcheck", "success" if ok else "failed",
                    db.now_iso(), db.now_iso(), msg)
        await self._publish_step(deploy_id, "healthcheck", "success" if ok else "failed",
                                 None, db.now_iso(), msg)
        if ok:
            return
        await self._rollback_after_failure(deploy_id, service, ctx, log, exec_sync, msg)

    async def _rollback_after_failure(self, deploy_id: str, service: dict, ctx, log,
                                      exec_sync, msg: str) -> None:
        """部署后的校验节点（健康检查 / 接口探活）失败：有可回滚目标就回滚，再抛错终止。"""
        rollback_fn = ROLLBACK.get(service["deploy_type"])
        if rollback_fn and ctx.state.get("rollback"):
            log(f"[rollback] {msg}，开始回滚上一版本")
            await self._publish_step(deploy_id, "rollback", "running", db.now_iso(), None, "")
            rb_ok, rb_msg = await asyncio.to_thread(
                rollback_fn, _CtxAdapter(ctx, log, exec_sync))
            db.add_step(deploy_id, "rollback", "success" if rb_ok else "failed",
                        db.now_iso(), db.now_iso(), rb_msg)
            await self._publish_step(deploy_id, "rollback", "success" if rb_ok else "failed",
                                     None, db.now_iso(), rb_msg)
            raise RuntimeError(f"{msg}；{rb_msg}")
        raise RuntimeError(msg)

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
        cache_root = settings.workspace_dir / ".cache" / service["name"]
        build_cache.prepare(build, workdir, cache_root, log)
        log(f"[build] {cmd}  (cwd={workdir})")
        rc = exec_sync(cmd, cwd=workdir, timeout=build.get("timeout_sec") or None)
        if rc != 0:
            raise RuntimeError(f"构建命令失败 (rc={rc})")
        build_cache.persist(build, workdir, cache_root, log)

    @staticmethod
    def _remote_probe(url: str, branch: str, log, cancel: threading.Event):
        """返回 (状态, 提交号)。状态：ok=读到远端提交；nobranch=远端没有该分支；error=网络不可达。"""
        from .executor import LocalExecutor
        seen: list[str] = []

        def capture(stream: str, line: str) -> None:
            seen.append(line)

        cmd = f"git {GIT_NET_OPTS} ls-remote --heads {url} refs/heads/{branch}"
        try:
            rc = LocalExecutor().run(cmd, Path.cwd(), os.environ, capture, cancel,
                                     timeout=GIT_TIMEOUT)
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
                                   lambda s, l: log(l), cancel, timeout=GIT_TIMEOUT)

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


# 节点类型 → Runner 上的执行器方法名。节点目录是封闭集合，这里必须一一对应。
def http_check(params: dict[str, Any], log=None) -> tuple[bool, str]:
    """部署后真实打一次业务接口：状态码 + 可选响应正文断言。"""
    url = str(params.get("url") or "").strip()
    if not url:
        return False, "接口探活地址为空"
    method = str(params.get("method") or "GET").upper()
    expect = int(params.get("expect_status") or 200)
    needle = str(params.get("expect_body") or "").strip()
    timeout = float(params.get("timeout_sec") or 15)
    if log:
        log(f"[check] {method} {url}（期望 {expect}"
            + (f" 且包含 {needle!r}" if needle else "") + "）")
    try:
        resp = httpx.request(method, url, timeout=timeout, follow_redirects=True)
    except Exception as exc:
        return False, f"接口探活请求失败：{type(exc).__name__}: {exc}"
    if resp.status_code != expect:
        return False, f"接口探活状态码 {resp.status_code}，期望 {expect}（{url}）"
    if needle and needle not in (resp.text or ""):
        return False, f"接口探活响应未包含 {needle!r}（{url}）"
    return True, f"接口探活通过：{method} {url} → {resp.status_code}"


def notify_wanted(on: str, status: str) -> bool:
    """节点级通知时机：always 全发，success / failure 按本次结果判定。"""
    mode = (on or "always").strip().lower()
    if mode == "success":
        return status == "success"
    if mode == "failure":
        return status != "success"
    return True


STAGE_HANDLERS: dict[str, str] = {
    "source.checkout": "_h_checkout",
    "check.preflight": "_h_preflight",
    "build.maven": "_h_build",
    "build.npm": "_h_build",
    "build.gradle": "_h_build",
    "build.command": "_h_build",
    "build.skip": "_h_build",
    "deploy.jar": "_h_deploy",
    "deploy.static": "_h_deploy",
    "deploy.docker": "_h_deploy",
    "check.health": "_h_health",
    "check.http": "_h_http",
    "notify.result": "_h_notify",
    "housekeeping.rotate": "_h_rotate",
}