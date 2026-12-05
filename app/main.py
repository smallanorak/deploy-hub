"""FastAPI 入口：服务列表、触发发布、历史记录、SSE 实时日志。"""
from __future__ import annotations

from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import db, events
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


@app.get("/api/meta")
def meta(_: None = Depends(_auth)):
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


@app.post("/api/services/{name}/deploy")
async def deploy(name: str, body: DeployBody = DeployBody(), _: None = Depends(_auth)):
    svc = settings.get_service(name)
    if not svc:
        raise HTTPException(404, "服务不存在")
    if not svc.get("enabled", True):
        raise HTTPException(409, "该服务已禁用")
    try:
        deploy_id = await runner.trigger(svc, body.reason)
    except BusyError as exc:
        raise HTTPException(409, str(exc))
    return {"deploy_id": deploy_id, "status": "running"}


@app.post("/api/deploys/{deploy_id}/cancel")
def cancel(deploy_id: str, _: None = Depends(_auth)):
    ok = runner.cancel(deploy_id)
    if not ok:
        raise HTTPException(404, "没有可取消的进行中任务")
    return {"cancelled": deploy_id}


@app.get("/api/deploys")
def deploys(limit: int = 50, service: str | None = None, _: None = Depends(_auth)):
    return db.list_deploys(limit=limit, service=service)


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
