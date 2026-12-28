"""FastAPI 入口：服务列表、发布队列、自动发布入口、回滚、审计、SSE 实时日志。"""
from __future__ import annotations

import os
import re
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import auth, db, events, guard, health, notify, pipeline, preview, service_store, users, webhook
from . import __version__
from .auth import User, client_ip, require, resolve
from .executor import terminate_all
from .runner import QueueFullError, runner
from .settings import BASE_DIR, settings

MAX_HOOK_BODY = 256 * 1024
START_TS = time.time()
LOCK_PATH = settings.data_dir / ".deploy-hub.lock"


@asynccontextmanager
async def lifespan(_: FastAPI):
    ok, why = guard.acquire_instance_lock(LOCK_PATH)
    if not ok:
        # 起两个实例会抢同一个 SQLite 与 workspace，宁可起不来也别互相踩
        raise RuntimeError(why)
    db.init_db()
    users.init_db()
    # 库里一个账号都没有时按环境变量种子建号，之后一律以库为准
    try:
        seeded = users.seed_from_env()
        if seeded:
            print(f"[deploy-hub] 首次初始化账号：{', '.join(seeded)}", flush=True)
    except Exception as exc:  # 账号种子失败不能挡住启动，管理员可在界面里建
        print(f"[deploy-hub] 账号初始化失败：{exc}", flush=True)
    # 上一进程可能被 kill 在发布途中：先把僵尸任务收尾，界面不留在"进行中"
    try:
        stale = db.recover_interrupted()
        if stale:
            print(f"[deploy-hub] 启动清理：{stale} 个中断的发布已标记为失败", flush=True)
    except Exception as exc:  # 清理失败不能挡住启动
        print(f"[deploy-hub] 启动清理失败：{exc}", flush=True)
    runner.start()  # 常驻 worker：即使没有新任务也等着队列
    try:
        yield
    finally:
        # 退出时把还在跑的构建树收掉：否则 systemd 重启后 mvn 变孤儿，
        # 继续往 releases 里写产物，下一次发布就会踩到半个版本
        killed = terminate_all()
        if killed:
            print(f"[deploy-hub] 退出清理：已终止 {killed} 个在跑的子进程", flush=True)
        guard.release_instance_lock(LOCK_PATH)


APP_VERSION = __version__

app = FastAPI(title="deploy-hub", version=APP_VERSION, lifespan=lifespan)

db.init_db()

WEB_DIR = BASE_DIR / "web"

VIEWER = require("viewer")
OPERATOR = require("operator")
ADMIN = require("admin")


class DeployBody(BaseModel):
    reason: str = "手动触发"
    branch: str | None = None


class ServiceConfigBody(BaseModel):
    """在线新增/编辑服务：两种载荷二选一。

    - `yaml`：粘贴整条配置（脚本/旧前端沿用）；
    - `service` + `stages`：界面向导的表单载荷，stages 是节点序列。
    """
    yaml: str | None = None
    service: dict | None = None
    stages: list | None = None


class PipelinePreviewBody(BaseModel):
    service: dict
    stages: list = []


class PipelineParseBody(BaseModel):
    yaml: str


class RollbackBody(BaseModel):
    target: str = "previous"  # previous 或某个 deploy_id
    reason: str = "手动回滚"


_BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,120}$")
_branch_cache: dict[str, tuple[float, list[str]]] = {}

# 一次 Maven 全量编译能刷出几十 MB 日志，整文件读进内存再回给浏览器会打爆进程
LOG_TAIL_LINES = 5000
LOG_TAIL_BYTES = 2_000_000
LOG_STAGE_RE = re.compile(r"^\[([a-z][a-z0-9]*)\]")
LOG_ERROR_RE = re.compile(r"^\[error\]|Exception|Traceback|失败|ERROR|FATAL|command failed", re.I)


def _parse_stage_list(value: str | None) -> set[str]:
    if not value:
        return set()
    return {p.strip().lower() for p in value.split(",") if p.strip()}


def _filter_log_lines(lines: list[str], q: str | None = None,
                      stages: set[str] | None = None, errors_only: bool = False,
                      tail: int | None = None) -> tuple[list[str], int]:
    """在已读尾部行上做关键字 / 阶段 / 错误 / 尾部行数过滤，返回 (过滤后行, 命中数)。

    多条件之间为 AND；阶段多值、错误正则内部为 OR。空参数不过滤。
    """
    q_norm = (q or "").strip().lower()
    stages = stages or set()
    out: list[str] = []
    for line in lines:
        if q_norm and q_norm not in line.lower():
            continue
        if stages:
            m = LOG_STAGE_RE.match(line)
            if not m or m.group(1) not in stages:
                continue
        if errors_only and not LOG_ERROR_RE.search(line):
            continue
        out.append(line)
    if tail:
        try:
            n = int(tail)
        except (TypeError, ValueError):
            n = 0
        if n > 0:
            out = out[-n:]
    return out, len(out)


def _stream_slice(lines: list[str], truncated: bool, skip: int) -> list[str]:
    """SSE 回放时按前端已拉到的行数切一段。

    日志被截断过时行号对不上（前端拿到的第一行是"仅显示最后 N 行"的提示），
    这种情况下宁可整段重放，也不能按 offset 切错行。
    """
    if truncated:
        return [f"（日志过长，仅回放最后 {len(lines)} 行）", *lines]
    if skip <= 0:
        return list(lines)
    return lines[skip:]


def _read_log_tail(path, max_lines: int = LOG_TAIL_LINES,
                   max_bytes: int = LOG_TAIL_BYTES) -> tuple[list[str], bool]:
    """只取日志尾部，返回 (行列表, 是否被截断)。"""
    size = path.stat().st_size
    with path.open("rb") as fh:
        if size > max_bytes:
            fh.seek(size - max_bytes)
            raw = fh.read()
            # 从中间切进去的第一行可能是半行，直接丢掉
            raw = raw.split(b"\n", 1)[1] if b"\n" in raw else raw
            truncated = True
        else:
            raw = fh.read()
            truncated = False
    lines = raw.decode("utf-8", "replace").splitlines()
    if len(lines) > max_lines:
        lines = lines[-max_lines:]
        truncated = True
    return lines, truncated


def _audit(request: Request, user: User, action: str, target: str = "", detail: str = "") -> None:
    try:
        db.add_audit(user.name, action, target, detail, client_ip(request))
    except Exception:  # 审计写失败不能影响主流程
        pass


def _disabled_reason(svc: dict) -> str | None:
    """返回不可操作原因；可操作时返回 None。归档优先于临时停用。"""
    if svc.get("archived"):
        return "该服务已归档，不走平台发布"
    if not svc.get("enabled", True):
        return "该服务已禁用"
    return None


def _runtime_warnings() -> list[dict[str, str]]:
    """磁盘 / 内存水位提示；前端顶栏据此显示黄条或红条。"""
    out: list[dict[str, str]] = []
    free = guard.disk_free_gb(settings.data_dir)
    level = guard.classify_disk(free, settings.disk_warn_gb, settings.disk_block_gb)
    if level == "blocked":
        out.append({"level": "error",
                    "text": f"磁盘仅剩 {free} GB，已停止接受新发布（阈值 {settings.disk_block_gb} GB）"})
    elif level == "degraded":
        out.append({"level": "warn", "text": f"磁盘剩余 {free} GB，建议清理 releases / 日志"})
    mem = guard.memory_snapshot()
    if mem["percent"] is not None and mem["percent"] >= settings.memory_warn_pct:
        out.append({"level": "warn",
                    "text": f"内存占用 {mem['percent']}%（{mem['used_mb']}/{mem['max_mb']} MB），"
                            f"并行构建可能被 cgroup 杀掉"})
    return out


def _ensure_disk_headroom() -> None:
    free = guard.disk_free_gb(settings.data_dir)
    if guard.classify_disk(free, settings.disk_warn_gb, settings.disk_block_gb) == "blocked":
        raise HTTPException(
            507, f"磁盘仅剩 {free} GB（阈值 {settings.disk_block_gb} GB），先清理 releases 或日志再发布")


@app.get("/api/meta")
def meta(request: Request):
    """公开探活接口：不返回敏感信息。带了有效令牌就顺带回身份，省一次请求。"""
    user = None
    try:
        u = resolve(request)
        if u.name != "anonymous":
            user = {"name": u.name, "role": u.role, "source": u.source,
                    "must_change_password": u.must_change_password}
    except HTTPException:
        user = None
    return {
        "version": APP_VERSION,
        "engine_status": "running" if runner.busy else ("queued" if runner.queue_len else "idle"),
        "current_deploy_id": runner.current_id,
        # 并发发布时可能同时有多个任务在跑，前端据此显示「发布中 N」
        "running": runner.running,
        "max_parallel": runner.max_parallel,
        "queue_len": runner.queue_len,
        "queue_max": runner.queue_max,
        # 队列明细（最多 20 条）：前端"排队中 N"面板据此展示谁在前面、等了多久
        "queue": runner.snapshot()[:20],
        "services_count": len(settings.services),
        # 只要配了 users、DEPLOY_HUB_TOKEN 或库里已有账号，前端就需要登录
        "auth_enabled": auth.auth_required(),
        # 库里有没有可登录的账号：前端据此决定主入口是登录卡片还是令牌框
        "login_enabled": users.login_enabled(),
        "user": user,
        "disk_free_gb": guard.disk_free_gb(settings.data_dir),
        "warnings": _runtime_warnings(),
    }


@app.get("/healthz")
def healthz():
    """给 systemd / Uptime Kuma / 云监控用的探活：不带鉴权，也不回任何敏感信息。"""
    db_ok = True
    db_error = ""
    try:
        db.ping()
    except Exception as exc:
        db_ok = False
        db_error = str(exc)
    free = guard.disk_free_gb(settings.data_dir)
    mem = guard.memory_snapshot()
    level = guard.classify_disk(free, settings.disk_warn_gb, settings.disk_block_gb)
    status = "ok" if db_ok and level != "blocked" else ("degraded" if db_ok else "error")
    body = {
        "status": status,
        "version": APP_VERSION,
        "uptime_sec": int(time.time() - START_TS),
        "engine_status": "running" if runner.busy else "idle",
        "running": len(runner.running),
        "queue_len": runner.queue_len,
        "max_parallel": runner.max_parallel,
        "disk_free_gb": free,
        "disk_level": level,
        "mem_used_mb": mem["used_mb"],
        "mem_max_mb": mem["max_mb"],
        "mem_percent": mem["percent"],
        "db_ok": db_ok,
        "db_error": db_error,
    }
    return JSONResponse(body, status_code=200 if db_ok else 503)


def _bearer(request: Request) -> str:
    """取本次请求携带的 Bearer 值：登出、改密要按"当前这一个会话"处理。"""
    header = request.headers.get("authorization", "")
    return header[7:].strip() if header.lower().startswith("bearer ") else ""


@app.get("/api/me")
def me(user: User = Depends(VIEWER)):
    return {
        "name": user.name,
        "role": user.role,
        "source": user.source,
        "must_change_password": user.must_change_password,
        "auth_enabled": auth.auth_required(),
    }


# ---------------- 账号与用户管理 ----------------

class LoginBody(BaseModel):
    username: str
    password: str


class ChangePasswordBody(BaseModel):
    old_password: str
    new_password: str


class UserCreateBody(BaseModel):
    username: str
    password: str
    role: str = users.DEFAULT_ROLE
    display_name: str = ""


class UserPatchBody(BaseModel):
    role: str | None = None
    enabled: bool | None = None
    display_name: str | None = None
    password: str | None = None


@app.post("/api/auth/login")
def auth_login(body: LoginBody, request: Request):
    """账号密码换会话令牌：前端拿到后与令牌同样走 Authorization 头。"""
    ip = client_ip(request)
    ua = request.headers.get("user-agent", "")
    try:
        out = users.login(body.username, body.password, ip, ua)
    except users.UserError as exc:
        db.add_audit(f"login({(body.username or '').strip()})", "auth.login_failed",
                     (body.username or "").strip(), exc.message, ip)
        raise HTTPException(exc.status, exc.message)
    db.add_audit(out["user"]["name"], "auth.login", out["user"]["name"],
                 f"以{users.role_label(out['user']['role'])}身份登录", ip)
    return out


@app.post("/api/auth/logout")
def auth_logout(request: Request, user: User = Depends(VIEWER)):
    users.logout(_bearer(request))
    db.add_audit(user.name, "auth.logout", user.name, "", client_ip(request))
    return {"ok": True}


@app.post("/api/auth/password")
def auth_change_password(body: ChangePasswordBody, request: Request,
                         user: User = Depends(VIEWER)):
    """"自己改密：必须验原密码；env/配置令牌不是账号，改不了。"""
    row = users.find_by_username(user.name)
    if not row:
        raise HTTPException(400, "当前身份是 API 令牌，不是可改密的账号")
    try:
        users.change_own_password(row["id"], body.old_password, body.new_password, _bearer(request))
    except users.UserError as exc:
        raise HTTPException(exc.status, exc.message)
    db.add_audit(user.name, "auth.password", user.name, "修改本人密码", client_ip(request))
    return {"ok": True}


@app.get("/api/users")
def api_list_users(_: User = Depends(ADMIN)):
    return {"users": users.list_users(), "roles": list(users.ROLES)}


@app.post("/api/users", status_code=201)
def api_create_user(body: UserCreateBody, request: Request, user: User = Depends(ADMIN)):
    try:
        created = users.create_user(body.username, body.password, body.role, body.display_name)
    except users.UserError as exc:
        raise HTTPException(exc.status, exc.message)
    db.add_audit(user.name, "user.create", created["username"],
                 f"角色 {users.role_label(created['role'])}", client_ip(request))
    return created


@app.patch("/api/users/{uid}")
def api_patch_user(uid: int, body: UserPatchBody, request: Request,
                   user: User = Depends(ADMIN)):
    actor = users.find_by_username(user.name)
    try:
        updated = users.patch_user(
            uid, actor_id=actor["id"] if actor else None,
            role=body.role, enabled=body.enabled,
            display_name=body.display_name, password=body.password)
    except users.UserError as exc:
        raise HTTPException(exc.status, exc.message)
    actions = [name for name, value in (
        ("角色", users.role_label(body.role) if body.role is not None else None),
        ("启用状态", body.enabled),
        ("显示名", body.display_name), ("重置密码", body.password)) if value is not None]
    db.add_audit(user.name, "user.update", updated["username"],
                 "、".join(actions) or "无变更", client_ip(request))
    return updated


@app.delete("/api/users/{uid}")
def api_delete_user(uid: int, request: Request, user: User = Depends(ADMIN)):
    target = users.get_user(uid)
    if not target:
        raise HTTPException(404, "用户不存在")
    actor = users.find_by_username(user.name)
    try:
        users.delete_user(uid, actor_id=actor["id"] if actor else None)
    except users.UserError as exc:
        raise HTTPException(exc.status, exc.message)
    db.add_audit(user.name, "user.delete", target["username"],
                 f"角色 {users.role_label(target['role'])}", client_ip(request))
    return {"ok": True}


# ---------------- 服务 ----------------

@app.get("/api/services")
def list_services(_: User = Depends(VIEWER)):
    svcs = settings.services
    with ThreadPoolExecutor(max_workers=3) as pool:
        healths = list(pool.map(health.probe_cached, svcs))
    out = []
    for svc, hstat in zip(svcs, healths):
        last = db.last_deploy(svc["name"])
        active = db.active_deploy_for(svc["name"])
        current = db.current_release(svc["name"])
        durations = sorted(db.recent_durations(svc["name"], 5))
        typical = durations[len(durations) // 2] if durations else None
        recent = db.recent_statuses(svc["name"], 10)
        out.append({
            "name": svc["name"],
            "description": svc.get("description", ""),
            "group": svc.get("group") or "",
            "deploy_type": svc.get("deploy_type"),
            "port": svc.get("port"),
            "enabled": svc.get("enabled", True),
            "archived": bool(svc.get("archived", False)),
            "keep_count": svc.get("keep_count"),
            "weight": runner.service_weight(svc),
            "git_url": (svc.get("git") or {}).get("url"),
            "branch": (svc.get("git") or {}).get("branch"),
            "health": hstat,
            "webhook": {
                "enabled": webhook.enabled(svc),
                "provider": webhook.provider(svc) if webhook.enabled(svc) else None,
            },
            "active": {
                "id": active["id"], "status": active["status"],
                "trigger": active.get("trigger"), "actor": active.get("trigger_actor"),
            } if active else None,
            "last_deploy": {
                "id": last["id"], "status": last["status"],
                "finished_at": last["finished_at"], "commit": last["commit"],
                "mode": last.get("mode"), "duration_ms": last.get("duration_ms"),
            } if last else None,
            # 线上当前版本 + 同服务最近 5 次成功发布的耗时中位数
            "current": {
                "id": current["id"], "commit": current["commit"],
                "finished_at": current["finished_at"], "mode": current.get("mode"),
            } if current else None,
            "typical_ms": typical,
            # 健康检查参数：发布弹窗里先说清「凭什么判定成功、失败会回滚」
            "healthcheck": {
                "url": (svc.get("healthcheck") or {}).get("url") or "",
                "expect_status": (svc.get("healthcheck") or {}).get("expect_status") or 200,
                "timeout_sec": (svc.get("healthcheck") or {}).get("timeout_sec") or 60,
                "interval_sec": (svc.get("healthcheck") or {}).get("interval_sec") or 2,
            },
            # 最近 10 次结果（旧→新），卡片上画小方块，悬停看时间与耗时
            "recent": [
                {"id": r["id"], "status": r["status"], "commit": r["commit"],
                 "duration_ms": r["duration_ms"], "at": r["ts"]}
                for r in reversed(recent)
            ],
        })
    return out


# 同步状态缓存：远端 ls-remote 一次要几百毫秒，12 个服务不能每次都问。
# key 带上「上次成功发布的提交」，发布成功后自然失效，不需要手工清缓存。
_SYNC_CACHE: dict[str, tuple[float, dict]] = {}
_SYNC_CACHE_LOCK = threading.Lock()
SYNC_TTL_SEC = 60
SYNC_TTL_UNKNOWN = 10


def _sync_info(svc: dict) -> dict:
    base = db.last_success_commit(svc["name"], "")
    branch = ((svc.get("git") or {}).get("branch") or "main").strip() or "main"
    key = f"{svc['name']}|{branch}|{base}"
    now = time.time()
    with _SYNC_CACHE_LOCK:
        hit = _SYNC_CACHE.get(key)
    if hit:
        ttl = SYNC_TTL_UNKNOWN if hit[1].get("state") == "unknown" else SYNC_TTL_SEC
        if now - hit[0] < ttl:
            return hit[1]
    info = preview.sync_state(svc, base)
    with _SYNC_CACHE_LOCK:
        if len(_SYNC_CACHE) > 200:
            _SYNC_CACHE.clear()
        _SYNC_CACHE[key] = (now, info)
    return info


@app.get("/api/summary")
def summary(_: User = Depends(VIEWER)):
    """一屏概览：哪些服务有未发布的新提交、24h 失败数、队列水位。

    远端并发问 3 个，失败按 unknown 降级返回，绝不因为一个仓库连不上让整页报错。
    """
    svcs = list(settings.services)
    with ThreadPoolExecutor(max_workers=3) as pool:
        infos = list(pool.map(_sync_info, svcs))

    counts = {"total": len(svcs), "behind": 0, "unknown": 0, "current": 0,
              "running": len(runner.running), "queue_len": runner.queue_len,
              "max_parallel": runner.max_parallel}
    per: dict[str, dict] = {}
    for svc, info in zip(svcs, infos):
        per[svc["name"]] = info
        st = info.get("state")
        if st == "behind":
            counts["behind"] += 1
        elif st == "unknown":
            counts["unknown"] += 1
        elif st == "current":
            counts["current"] += 1

    since = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat(timespec="seconds")
    counts["failures_24h"] = db.count_status_since("failed", since)
    return {"counts": counts, "services": per,
            "generated_at": db.now_iso(), "ttl_sec": SYNC_TTL_SEC}


@app.get("/api/metrics")
def metrics(days: int = 7, _: User = Depends(VIEWER)):
    """近 N 天的发布成绩：整体与按服务的成功率、P50/P95 耗时。

    只看已结束的任务；指标是排障参考，不参与任何发布判定。
    """
    days = max(1, min(int(days or 7), 90))
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
    data = db.metrics_since(since)
    data["days"] = days
    data["since"] = since
    return data


@app.get("/api/services/{name}")
def service_detail(name: str, _: User = Depends(VIEWER)):
    svc = settings.get_service(name)
    if not svc:
        raise HTTPException(404, "服务不存在")
    # 不回显任何疑似密钥字段
    safe = {k: v for k, v in svc.items() if k not in ("env",)}
    if isinstance(safe.get("webhook"), dict):
        safe["webhook"] = {**safe["webhook"], "secret": "***" if safe["webhook"].get("secret") else ""}
    # stages 是配置里显式写的；effective_stages 是实际生效序列（可能由部署形态生成）
    explicit = safe.get("stages")
    try:
        effective = pipeline.normalize_stages(svc)
    except pipeline.PipelineError as exc:
        raise HTTPException(422, f"该服务的流水线配置不合法：{exc}")
    safe["stages"] = explicit
    safe["effective_stages"] = effective
    # 配置里存的 stages 总是规范化后的完整序列，光看有没有 stages 判断不出来源，
    # 用 stages_source 记录：explicit=人编排的，generated=由部署形态生成的
    source = safe.get("stages_source")
    safe["stages_generated"] = (source == "generated") if source else (not explicit)
    return safe


@app.get("/api/pipeline/catalog")
def pipeline_catalog(_: User = Depends(VIEWER)):
    """节点库：类型、类目、参数字段与默认流水线，前端据此渲染编排器。"""
    return {
        "catalog": pipeline.catalog_payload(),
        "defaults": {k: list(v) for k, v in pipeline.DEFAULTS.items()},
        "p1": list(pipeline.P1_NODES),
    }


@app.post("/api/pipeline/preview")
def pipeline_preview(body: PipelinePreviewBody, _: User = Depends(OPERATOR)):
    """编排器右侧那块「保存前确认」：校验节点序列并给出生成的配置。"""
    svc = dict(body.service)
    svc["stages"] = body.stages
    problems = pipeline.validate_stages(body.stages, svc.get("deploy_type"))
    errors = [p for p in problems if p["level"] == "error"]
    yaml_text = ""
    if not errors:
        try:
            pipeline.sync_legacy_fields(svc)
            yaml_text = pipeline.stages_yaml(svc, pipeline.normalize_stages(svc))
        except pipeline.PipelineError as exc:
            errors.append({"level": "error", "message": str(exc), "index": None, "field": None})
    return {"ok": not errors, "problems": problems, "yaml": yaml_text}


@app.post("/api/pipeline/parse")
def pipeline_parse(body: PipelineParseBody, _: User = Depends(ADMIN)):
    """高级 YAML 模式切回节点视图：按同一套校验解析，解析不了就把原因原样回给前端。"""
    try:
        svc = service_store.parse_text(body.yaml)
    except service_store.ConfigError as exc:
        raise HTTPException(422, str(exc))
    safe = {k: v for k, v in svc.items() if k != "env"}
    return {"service": safe, "stages": pipeline.normalize_stages(svc)}


@app.get("/api/services/{name}/yaml")
def service_yaml(name: str, _: User = Depends(ADMIN)):
    """给「编辑」弹窗用：返回可编辑的 YAML 文本（env 不回显）。

    只给 admin：导出的 YAML 里带 webhook.secret，viewer/operator 拿到就等于拿到仓库侧密钥；
    页面上的「编辑」按钮本来也只对 admin 显示。
    """
    svc = settings.get_service(name)
    if not svc:
        raise HTTPException(404, "服务不存在")
    return {"name": name, "yaml": service_store.as_yaml(svc)}


@app.post("/api/services", status_code=201)
def create_service(body: ServiceConfigBody, request: Request, user: User = Depends(ADMIN)):
    """新增服务：写回 services.local.yaml 并热重载，不需要重启进程。"""
    try:
        svc = service_store.upsert(service_store.parse_payload(body.model_dump()), must_be_new=True)
    except service_store.ConfigError as exc:
        raise HTTPException(422, str(exc))
    _audit(request, user, "service.create", svc["name"])
    return {"name": svc["name"], "services_count": len(settings.services)}


@app.put("/api/services/{name}")
def update_service(name: str, body: ServiceConfigBody, request: Request,
                   user: User = Depends(ADMIN)):
    try:
        svc = service_store.upsert(service_store.parse_payload(body.model_dump()), expect_name=name)
    except service_store.ConfigError as exc:
        raise HTTPException(422, str(exc))
    _audit(request, user, "service.update", svc["name"])
    return {"name": svc["name"], "services_count": len(settings.services)}


@app.delete("/api/services/{name}")
def delete_service(name: str, request: Request, user: User = Depends(ADMIN)):
    active = db.active_deploy_for(name)
    if active:
        raise HTTPException(409, "该服务正在排队或发布中，结束后再删除配置")
    if not service_store.remove(name):
        raise HTTPException(404, "服务不存在")
    _audit(request, user, "service.delete", name)
    return {"deleted": name, "services_count": len(settings.services)}


@app.post("/api/reload")
def reload_config(request: Request, user: User = Depends(ADMIN)):
    """手工改完 yaml 后调用：重读配置并热替换服务清单。"""
    try:
        settings.reload()
    except Exception as exc:  # YAML 写坏时不要打挂进程
        raise HTTPException(422, f"重新加载失败：{exc}")
    health.clear_cache()
    _audit(request, user, "config.reload")
    return {"services_count": len(settings.services),
            "names": [s.get("name") for s in settings.services]}


@app.get("/api/services/{name}/branches")
def service_branches(name: str, refresh: bool = False, _: User = Depends(VIEWER)):
    """列出远端分支；结果缓存 60 秒，避免每次点开弹窗都连远程。"""
    svc = settings.get_service(name)
    if not svc:
        raise HTTPException(404, "服务不存在")
    git = svc.get("git") or {}
    url = git.get("url")
    default = git.get("branch") or "main"
    if not url:
        return {"default": default, "branches": [default], "source": "config"}

    hit = _branch_cache.get(url)
    if hit and not refresh and time.time() - hit[0] < 60:
        return {"default": default, "branches": hit[1], "source": "cache"}

    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "echo"}
    try:
        out = subprocess.run(["git", "ls-remote", "--heads", url],
                             capture_output=True, text=True, timeout=20, env=env)
    except subprocess.TimeoutExpired:
        return {"default": default, "branches": [default], "source": "timeout",
                "warning": "查询远端分支超时，仅显示默认分支"}
    if out.returncode != 0:
        return {"default": default, "branches": [default], "source": "error",
                "warning": (out.stderr or "").strip()[:300] or "查询远端分支失败"}

    names = []
    for line in out.stdout.splitlines():
        parts = line.split("refs/heads/", 1)
        if len(parts) == 2:
            names.append(parts[1].strip())
    names = sorted(set(names))
    if default in names:
        names.remove(default)
        names.insert(0, default)
    elif not names:
        names = [default]
    _branch_cache[url] = (time.time(), names)
    return {"default": default, "branches": names, "source": "remote"}


# ---------------- 发布 / 队列 ----------------

@app.get("/api/queue")
def queue(_: User = Depends(VIEWER)):
    return {
        "queue_max": runner.queue_max,
        "max_parallel": runner.max_parallel,
        "running": runner.running,
        "current": {
            "deploy_id": runner.current_id,
        } if runner.current_id else None,
        "items": runner.snapshot(),
    }


@app.get("/api/services/{name}/preview")
def service_preview(name: str, branch: str | None = None, _: User = Depends(VIEWER)):
    """发布前变更预览：上次成功发布到远端最新提交之间的提交与改动统计。"""
    svc = settings.get_service(name)
    if not svc:
        raise HTTPException(404, "服务不存在")
    b = (branch or "").strip() or (svc.get("git") or {}).get("branch") or "main"
    if not _BRANCH_RE.match(b):
        raise HTTPException(422, "分支名不合法")
    out = preview.compute(svc, b)
    out["branch"] = b
    return out


@app.post("/api/services/{name}/deploy", status_code=202)
async def deploy(name: str, request: Request, body: DeployBody = DeployBody(),
                 user: User = Depends(OPERATOR)):
    svc = settings.get_service(name)
    if not svc:
        raise HTTPException(404, "服务不存在")
    reason = _disabled_reason(svc)
    if reason:
        raise HTTPException(409, reason)
    _ensure_disk_headroom()
    branch = (body.branch or "").strip() or None
    if branch and not _BRANCH_RE.match(branch):
        raise HTTPException(422, "分支名不合法")
    try:
        res = await runner.trigger(svc, body.reason, branch, actor=user.name)
    except QueueFullError as exc:
        raise HTTPException(429, str(exc))
    _audit(request, user, "deploy.start", name,
           f"branch={res['branch']} position={res.get('position')}")
    if res.get("duplicate"):
        return JSONResponse(
            {"deploy_id": res["deploy_id"], "status": "queued", "duplicate": True,
             "queued": True, "position": res.get("position"), "ahead": res.get("ahead"),
             "branch": res["branch"], "message": "同一提交已在队列中，未重复排队"},
            status_code=200)
    return {"deploy_id": res["deploy_id"], "status": "queued", "queued": True,
            "position": res.get("position"), "branch": res["branch"],
            "ahead": res.get("ahead", max(0, (res.get("position") or 1) - 1))}


@app.post("/api/deploys/{deploy_id}/cancel")
def cancel(deploy_id: str, request: Request, user: User = Depends(OPERATOR)):
    ok = runner.cancel(deploy_id)
    if not ok:
        raise HTTPException(404, "没有可取消的进行中任务")
    _audit(request, user, "deploy.cancel", deploy_id)
    return {"cancelled": deploy_id}


# ---------------- 回滚 ----------------

@app.get("/api/services/{name}/releases")
def service_releases(name: str, _: User = Depends(VIEWER)):
    """可回滚的目标版本（成功且有产物）。first 表示最近一次成功版本。"""
    svc = settings.get_service(name)
    if not svc:
        raise HTTPException(404, "服务不存在")
    rows = db.success_deploys(name, limit=20)
    current_artifact = rows[0]["artifact"] if rows else None
    releases = [{**r, "is_current": r["artifact"] == current_artifact} for r in rows]

    # 回滚能不能成，取决于产物还在不在：docker 看本地镜像（prune 按 keep_count 删），
    # jar/static 看 releases/<服务>/<artifact> 目录（rotate_dirs 同样按 keep_count 删）。
    # 这里统一标出 available，页面上把已清理的版本置灰，免得点了才报"版本目录已被轮转清理"。
    if svc.get("deploy_type") == "docker":
        from .deployers import docker_image_available
        ids = [str(r["artifact"]).split("|", 1)[1]
               for r in releases if r.get("artifact") and "|" in str(r["artifact"])]
        alive = docker_image_available(ids)
        for r in releases:
            art = str(r.get("artifact") or "")
            if "|" in art:
                r["available"] = alive.get(art.split("|", 1)[1], True)
    elif svc.get("deploy_type") in ("jar", "static"):
        base = settings.releases_dir / name
        for r in releases:
            art = str(r.get("artifact") or "").strip()
            if not art:
                continue
            r["available"] = (base / art).is_dir()

    return {
        "service": name,
        "deploy_type": svc.get("deploy_type"),
        "rollback_supported": svc.get("deploy_type") in ("jar", "static", "docker"),
        "releases": releases,
    }


@app.post("/api/services/{name}/rollback", status_code=202)
async def rollback_service(name: str, request: Request, body: RollbackBody = RollbackBody(),
                           user: User = Depends(OPERATOR)):
    svc = settings.get_service(name)
    if not svc:
        raise HTTPException(404, "服务不存在")
    if svc.get("deploy_type") not in ("jar", "static", "docker"):
        raise HTTPException(409, f"{svc.get('deploy_type')} 类型不支持回滚")
    reason = _disabled_reason(svc)
    if reason:
        raise HTTPException(409, reason)

    target = (body.target or "previous").strip()
    if target == "previous":
        row = db.last_success_deploy(name)
        if not row:
            raise HTTPException(409, "没有可回滚的历史版本（还没有成功发布记录）")
        target = row["id"]

    row = db.get_deploy(target)
    if not row or row.get("service_name") != name:
        raise HTTPException(404, "回滚目标版本不存在或不属于该服务")
    if row["status"] != "success":
        raise HTTPException(409, "只能回滚到成功发布过的版本")
    if not (row.get("artifact") or "").strip():
        raise HTTPException(409, "目标版本没有产物标识（旧记录或异形部署），无法回滚")

    try:
        res = await runner.trigger(svc, f"回滚到 {target}", row.get("branch"),
                                   actor=user.name, mode="rollback", parent_id=target)
    except QueueFullError as exc:
        raise HTTPException(429, str(exc))
    _audit(request, user, "deploy.rollback", name, f"target={target} reason={body.reason}")
    return {"deploy_id": res["deploy_id"], "status": "queued", "queued": True,
            "target": target, "position": res.get("position"),
            "ahead": res.get("ahead"), "mode": "rollback"}


# ---------------- 自动发布（webhook） ----------------

@app.post("/api/hooks/{name}")
async def hook(name: str, request: Request):
    svc = settings.get_service(name)
    if not svc:
        raise HTTPException(404, "服务不存在")
    reason = _disabled_reason(svc)
    if reason:
        return {"ignored": reason}
    if not webhook.enabled(svc):
        raise HTTPException(404, "该服务未开启自动发布")
    _ensure_disk_headroom()

    ip = client_ip(request)
    if not webhook.allow_ip(svc, ip):
        db.add_audit(f"webhook({webhook.provider(svc)})", "hook.denied", name, "来源 IP 不在白名单", ip)
        raise HTTPException(403, "来源 IP 不在白名单")

    # 先看声明的长度，别把几十 MB 的请求整个读进内存再拒绝
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > MAX_HOOK_BODY:
        raise HTTPException(413, "webhook 请求体过大")

    body = await request.body()
    if len(body) > MAX_HOOK_BODY:
        raise HTTPException(413, "webhook 请求体过大")
    headers = {k.lower(): v for k, v in request.headers.items()}

    ok, msg = webhook.verify(svc, headers, body)
    if not ok:
        db.add_audit(f"webhook({webhook.provider(svc)})", "hook.denied", name, msg, ip)
        raise HTTPException(401, msg)

    payload = webhook.parse_body(body)
    if not webhook.is_push_event(svc, headers, payload):
        return {"ignored": "非 push 事件"}
    info = webhook.parse(svc, payload)
    if info["deleted"]:
        return {"ignored": "分支删除事件，忽略"}
    # generic 触发常常只带 commit：分支缺省时回落到服务配置的分支，再走范围校验
    if not info["branch"]:
        info["branch"] = str((svc.get("git") or {}).get("branch") or "")

    actor = f"webhook:{webhook.provider(svc)}"
    db.add_audit(actor, "hook.received", name,
                 f"branch={info['branch']} commit={info['commit'][:8]}", ip)

    if not webhook.branch_allowed(svc, info["branch"]):
        return {"ignored": f"分支 {info['branch'] or '(空)'} 不在自动发布范围"}
    if not webhook.match_paths(svc, info["changed_paths"]):
        return {"ignored": "变更文件不在 watch_paths 范围"}

    commit = (info["commit"] or "").strip()
    if commit:
        dup = db.recent_deploy_by_commit(name, commit)
        if dup and dup["status"] in ("queued", "running", "success"):
            return {"duplicate": True, "deploy_id": dup["id"], "status": dup["status"],
                    "ignored": "该提交已发布过或正在排队"}

    try:
        res = await runner.trigger(svc, f"自动发布（{webhook.provider(svc)}）", info["branch"],
                                   actor=actor, commit=commit)
    except QueueFullError as exc:
        db.add_audit(actor, "hook.queue_full", name, str(exc), ip)
        raise HTTPException(503, str(exc))
    db.add_audit(actor, "deploy.webhook", name,
                 f"commit={commit[:8]} branch={info['branch']} deploy={res['deploy_id']}", ip)
    return {"deploy_id": res["deploy_id"], "status": "queued",
            "queued": True, "duplicate": res.get("duplicate", False),
            "position": res.get("position"), "branch": info["branch"], "commit": commit}


# ---------------- 历史 / 审计 ----------------

@app.get("/api/deploys")
def deploys(limit: int = 50, service: str | None = None, offset: int = 0,
            status: str | None = None, q: str | None = None,
            since: datetime | None = None, until: datetime | None = None,
            _: User = Depends(VIEWER)):
    # 带时区的按原样归一，不带时区的按 UTC 处理（前端始终传 toISOString 的 Z 结尾串）
    def _ts(v):
        return v.isoformat(timespec="seconds") if v else None
    return db.list_deploys(limit=limit, service=service, offset=offset,
                           status=status, q=q, since=_ts(since), until=_ts(until))


@app.get("/api/deploys/{deploy_id}")
def deploy_detail(deploy_id: str, _: User = Depends(VIEWER)):
    row = db.get_deploy(deploy_id)
    if not row:
        raise HTTPException(404, "发布记录不存在")
    return row


def _slice_log_lines(lines: list[str], offset: int) -> tuple[list[str], int]:
    """按前端已渲染行数切片；offset 越界/为负都夹到合法范围。"""
    total = len(lines)
    start = max(0, min(int(offset or 0), total))
    return lines[start:], start


@app.get("/api/deploys/{deploy_id}/log")
def deploy_log(deploy_id: str, offset: int = 0, q: str | None = None,
               stage: str | None = None, errors: str | None = None,
               tail: str | None = None, _: User = Depends(VIEWER)):
    row = db.get_deploy(deploy_id)
    if not row:
        raise HTTPException(404, "发布记录不存在")
    path = db.log_path(deploy_id)
    if not path.exists():
        raise HTTPException(404, "日志不存在")
    lines, truncated = _read_log_tail(path)
    raw_total = len(lines)

    stages = _parse_stage_list(stage)
    errors_only = (errors or "").strip().lower() in ("1", "true")
    try:
        tail_n = int(tail) if tail else None
    except (TypeError, ValueError):
        tail_n = None
    has_filter = bool((q or "").strip()) or bool(stages) or errors_only or (tail_n and tail_n > 0)

    if has_filter:
        # 带任一过滤条件视为重查命中结果，忽略 offset，返回过滤后尾部全量
        lines, matched = _filter_log_lines(lines, q=q, stages=stages,
                                           errors_only=errors_only, tail=tail_n)
        tail_lines, start = lines, 0
    else:
        lines, matched = _filter_log_lines(lines)
        tail_lines, start = _slice_log_lines(lines, offset)

    if truncated:
        tail_lines = [f"（日志过长，仅显示最后 {LOG_TAIL_LINES} 行）", *tail_lines]
    body = "\n".join(tail_lines)
    return PlainTextResponse(body + ("\n" if body else ""),
                             media_type="text/plain; charset=utf-8",
                             headers={
                                 "X-Log-Truncated": "1" if truncated else "0",
                                 "X-Log-Total": str(raw_total),
                                 "X-Log-Matched": str(matched),
                                 "X-Log-Offset": str(start),
                             })


@app.get("/api/deploys/{deploy_id}/stream")
async def deploy_stream(deploy_id: str, offset: int = 0, q: str | None = None,
                        stage: str | None = None, errors: str | None = None,
                        tail: str | None = None, _: User = Depends(VIEWER)):
    import json

    row = db.get_deploy(deploy_id)
    if not row:
        # 不存在的 id 直接 404；否则 SSE 会挂着一个永不发数据的连接
        raise HTTPException(404, "发布记录不存在")

    # offset = 前端已经拉到内存里的日志行数：多端/窄带下前端会先 GET /log 补齐，
    # 若整段日志再回放一遍，界面里就会出现两份一样的行（发布太快时必然复现）。
    skip = max(0, offset)
    path = db.log_path(deploy_id)

    stages = _parse_stage_list(stage)
    errors_only = (errors or "").strip().lower() in ("1", "true")
    try:
        tail_n = int(tail) if tail else None
    except (TypeError, ValueError):
        tail_n = None
    has_filter = bool((q or "").strip()) or bool(stages) or errors_only or (tail_n and tail_n > 0)

    def replay_lines() -> list[str]:
        """按 offset 切出需要补发的行；读盘失败就当没有日志。"""
        if not path.exists():
            return []
        try:
            lines, truncated = _read_log_tail(path)
        except OSError:
            return []
        if has_filter:
            lines, _ = _filter_log_lines(lines, q=q, stages=stages,
                                         errors_only=errors_only, tail=tail_n)
            return lines
        return _stream_slice(lines, truncated, skip)

    async def gen():
        # 已结束的历史任务：直接回放日志后收尾，不再空等
        if row["status"] in ("success", "failed", "cancelled"):
            for line in replay_lines():
                yield f"event: line\ndata: {json.dumps(line, ensure_ascii=False)}\n\n"
            yield (f"event: { 'done' if row['status'] == 'success' else 'failed' }\n"
                   f"data: {json.dumps({'status': row['status'], 'commit': row.get('commit'), 'error': row.get('error')}, ensure_ascii=False)}\n\n")
            return
        # 还在跑：把前端补齐之后新落盘的行先补一遍，再转增量事件
        if skip:
            for line in replay_lines():
                yield f"event: line\ndata: {json.dumps(line, ensure_ascii=False)}\n\n"
        async for item in events.stream(deploy_id):
            yield f"event: {item['event']}\ndata: {json.dumps(item['data'], ensure_ascii=False)}\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/api/audit")
def audit(limit: int = 50, offset: int = 0, actor: str | None = None,
          action: str | None = None, _: User = Depends(ADMIN)):
    return db.list_audit(limit=limit, offset=offset, actor=actor, action=action)


@app.get("/api/notify")
def notify_channels(_: User = Depends(VIEWER)):
    """当前配了哪些通知渠道（地址打码），没配就返回空列表。"""
    return {"channels": notify.list_channels(), "default_mode": notify.notify_mode()}


@app.post("/api/notify/test")
def notify_test(request: Request, only: str | None = None,
                user: User = Depends(ADMIN)):
    """给已配渠道各发一条测试消息，返回逐条结果，便于配完地址后立刻自检。"""
    targets = [t.strip() for t in (only or "").split(",") if t.strip()]
    results = notify.probe(only=targets)
    if not results:
        raise HTTPException(status_code=404, detail="没有已配置的通知渠道")
    _audit(request, user, "notify.test",
           detail=",".join(f"{r['type']}:{'ok' if r['ok'] else 'fail'}" for r in results))
    return {"results": results, "ok": sum(1 for r in results if r["ok"]), "total": len(results)}


# 单页前端（web 目录由前端工程提供，未就绪时跳过挂载，不影响 API）
if WEB_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")


@app.get("/")
def index():
    if not (WEB_DIR / "index.html").exists():
        return {"message": "frontend not ready", "web_dir": str(WEB_DIR)}
    return FileResponse(WEB_DIR / "index.html")
