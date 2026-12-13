"""FastAPI 入口：服务列表、触发发布、历史记录、SSE 实时日志。"""
from __future__ import annotations

import os
import re
import subprocess
import time
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import db, events, service_store
from .runner import BusyError, runner
from .settings import BASE_DIR, settings

app = FastAPI(title="deploy-hub", version="0.1.0")

db.init_db()

WEB_DIR = BASE_DIR / "web"


def _auth(request: Request) -> None:
    if not settings.token:
        return
    auth = request.headers.get("Authorization", "")
    expected = f"Bearer {settings.token}"
    if auth != expected:
        raise HTTPException(status_code=401, detail="无效或缺失的访问令牌")


class DeployBody(BaseModel):
    reason: str = "手动触发"
    branch: str | None = None


class ServiceConfigBody(BaseModel):
    """在线新增/编辑服务：正文就是一段服务 YAML。"""
    yaml: str


_BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,120}$")
_branch_cache: dict[str, tuple[float, list[str]]] = {}


@app.get("/api/meta")
def meta():
    """公开探活接口：不返回敏感信息，前端据此判断是否需要显示令牌输入框。"""
    return {
        "version": "0.1.0",
        "engine_status": "running" if runner.busy else "idle",
        "current_deploy_id": runner.current_id,
        "services_count": len(settings.services),
        "auth_enabled": bool(settings.token),
    }


@app.get("/api/services")
def list_services(_: None = Depends(_auth)):
    out = []
    for svc in settings.services:
        last = db.last_deploy(svc["name"])
        out.append({
            "name": svc["name"],
            "description": svc.get("description", ""),
            "deploy_type": svc.get("deploy_type"),
            "port": svc.get("port"),
            "enabled": svc.get("enabled", True),
            "keep_count": svc.get("keep_count"),
            "git_url": (svc.get("git") or {}).get("url"),
            "branch": (svc.get("git") or {}).get("branch"),
            "last_deploy": {
                "id": last["id"], "status": last["status"],
                "finished_at": last["finished_at"], "commit": last["commit"],
            } if last else None,
        })
    return out


@app.get("/api/services/{name}")
def service_detail(name: str, _: None = Depends(_auth)):
    svc = settings.get_service(name)
    if not svc:
        raise HTTPException(404, "服务不存在")
    # 不回显任何疑似密钥字段
    safe = {k: v for k, v in svc.items() if k not in ("env",)}
    return safe


@app.get("/api/services/{name}/yaml")
def service_yaml(name: str, _: None = Depends(_auth)):
    """给「编辑」弹窗用：返回可编辑的 YAML 文本（env 不回显）。"""
    svc = settings.get_service(name)
    if not svc:
        raise HTTPException(404, "服务不存在")
    return {"name": name, "yaml": service_store.as_yaml(svc)}


@app.post("/api/services", status_code=201)
def create_service(body: ServiceConfigBody, _: None = Depends(_auth)):
    """新增服务：写回 services.local.yaml 并热重载，不需要重启进程。"""
    try:
        svc = service_store.upsert(service_store.parse_text(body.yaml), must_be_new=True)
    except service_store.ConfigError as exc:
        raise HTTPException(422, str(exc))
    return {"name": svc["name"], "services_count": len(settings.services)}


@app.put("/api/services/{name}")
def update_service(name: str, body: ServiceConfigBody, _: None = Depends(_auth)):
    try:
        svc = service_store.upsert(service_store.parse_text(body.yaml), expect_name=name)
    except service_store.ConfigError as exc:
        raise HTTPException(422, str(exc))
    return {"name": svc["name"], "services_count": len(settings.services)}


@app.delete("/api/services/{name}")
def delete_service(name: str, _: None = Depends(_auth)):
    if runner.current_id:
        row = db.get_deploy(runner.current_id)
        if row and row.get("service_name") == name:
            raise HTTPException(409, "该服务正在发布，结束后再删除配置")
    if not service_store.remove(name):
        raise HTTPException(404, "服务不存在")
    return {"deleted": name, "services_count": len(settings.services)}


@app.post("/api/reload")
def reload_config(_: None = Depends(_auth)):
    """手工改完 yaml 后调用：重读配置并热替换服务清单。"""
    try:
        settings.reload()
    except Exception as exc:  # YAML 写坏时不要打挂进程
        raise HTTPException(422, f"重新加载失败：{exc}")
    return {"services_count": len(settings.services),
            "names": [s.get("name") for s in settings.services]}


@app.get("/api/services/{name}/branches")
def service_branches(name: str, refresh: bool = False, _: None = Depends(_auth)):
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


@app.post("/api/services/{name}/deploy")
async def deploy(name: str, body: DeployBody = DeployBody(), _: None = Depends(_auth)):
    svc = settings.get_service(name)
    if not svc:
        raise HTTPException(404, "服务不存在")
    if not svc.get("enabled", True):
        raise HTTPException(409, "该服务已禁用")
    branch = (body.branch or "").strip() or None
    if branch and not _BRANCH_RE.match(branch):
        raise HTTPException(422, "分支名不合法")
    try:
        deploy_id = await runner.trigger(svc, body.reason, branch)
    except BusyError as exc:
        raise HTTPException(409, str(exc))
    return {"deploy_id": deploy_id, "status": "running", "branch": branch or (svc.get("git") or {}).get("branch") or "main"}


@app.post("/api/deploys/{deploy_id}/cancel")
def cancel(deploy_id: str, _: None = Depends(_auth)):
    ok = runner.cancel(deploy_id)
    if not ok:
        raise HTTPException(404, "没有可取消的进行中任务")
    return {"cancelled": deploy_id}


@app.get("/api/deploys")
def deploys(limit: int = 50, service: str | None = None, offset: int = 0,
            _: None = Depends(_auth)):
    return db.list_deploys(limit=limit, service=service, offset=offset)


@app.get("/api/deploys/{deploy_id}")
def deploy_detail(deploy_id: str, _: None = Depends(_auth)):
    row = db.get_deploy(deploy_id)
    if not row:
        raise HTTPException(404, "发布记录不存在")
    return row


@app.get("/api/deploys/{deploy_id}/log")
def deploy_log(deploy_id: str, _: None = Depends(_auth)):
    path = db.log_path(deploy_id)
    if not path.exists():
        raise HTTPException(404, "日志不存在")
    return FileResponse(path, media_type="text/plain; charset=utf-8")


@app.get("/api/deploys/{deploy_id}/stream")
async def deploy_stream(deploy_id: str, _: None = Depends(_auth)):
    import json

    async def gen():
        row = db.get_deploy(deploy_id)
        # 已结束的历史任务：直接回放日志后收尾，不再空等
        if row and row["status"] in ("success", "failed", "cancelled"):
            path = db.log_path(deploy_id)
            if path.exists():
                for line in path.read_text(encoding="utf-8").splitlines():
                    yield f"event: line\ndata: {json.dumps(line, ensure_ascii=False)}\n\n"
            yield (f"event: { 'done' if row['status'] == 'success' else 'failed' }\n"
                   f"data: {json.dumps({'status': row['status'], 'commit': row.get('commit'), 'error': row.get('error')}, ensure_ascii=False)}\n\n")
            return
        async for item in events.stream(deploy_id):
            yield f"event: {item['event']}\ndata: {json.dumps(item['data'], ensure_ascii=False)}\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# 单页前端（web 目录由前端工程提供，未就绪时跳过挂载，不影响 API）
if WEB_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")


@app.get("/")
def index():
    if not (WEB_DIR / "index.html").exists():
        return {"message": "frontend not ready", "web_dir": str(WEB_DIR)}
    return FileResponse(WEB_DIR / "index.html")
