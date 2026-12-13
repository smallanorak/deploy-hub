"""SQLite 发布记录：deploys 主表 + deploy_steps 步骤表。

日志全文不落库，写 data/logs/<deploy_id>.log；库里只存摘要与状态。
"""
from __future__ import annotations

import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .settings import settings

_lock = threading.Lock()
_db_path = settings.data_dir / "deploys.db"


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(_db_path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with _lock, _conn() as c:
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS deploys (
                id TEXT PRIMARY KEY,
                service_name TEXT NOT NULL,
                trigger TEXT,
                branch TEXT,
                status TEXT NOT NULL,
                "commit" TEXT,
                started_at TEXT,
                finished_at TEXT,
                duration_ms INTEGER,
                error TEXT,
                log_path TEXT
            );
            CREATE TABLE IF NOT EXISTS deploy_steps (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                deploy_id TEXT NOT NULL,
                name TEXT NOT NULL,
                status TEXT NOT NULL,
                started_at TEXT,
                finished_at TEXT,
                summary TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_deploys_service ON deploys(service_name);
            CREATE INDEX IF NOT EXISTS idx_deploys_started ON deploys(started_at DESC);
            """
        )
        # 轻量迁移：老库补 branch 列（SQLite 不支持 IF NOT EXISTS ADD COLUMN）
        cols = {r["name"] for r in c.execute("PRAGMA table_info(deploys)").fetchall()}
        if "branch" not in cols:
            c.execute("ALTER TABLE deploys ADD COLUMN branch TEXT")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def log_path(deploy_id: str) -> Path:
    return settings.data_dir / "logs" / f"{deploy_id}.log"


def create_deploy(deploy_id: str, service_name: str, trigger: str,
                  branch: str | None = None) -> None:
    with _lock, _conn() as c:
        c.execute(
            "INSERT INTO deploys(id, service_name, trigger, branch, status, started_at, log_path)"
            " VALUES(?,?,?,?,?,?,?)",
            (deploy_id, service_name, trigger, branch, "running", now_iso(),
             str(log_path(deploy_id))),
        )


def finish_deploy(deploy_id: str, status: str, commit: str | None,
                  duration_ms: int | None, error: str | None) -> None:
    with _lock, _conn() as c:
        c.execute(
            'UPDATE deploys SET status=?, "commit"=?, finished_at=?, duration_ms=?, error=?'
            " WHERE id=?",
            (status, commit, now_iso(), duration_ms, error, deploy_id),
        )


def add_step(deploy_id: str, name: str, status: str,
             started_at: str, finished_at: str | None, summary: str) -> None:
    """按 (deploy_id, name) 幂等写：先插 running，结束时就地更新同一行。

    这样接口快照里能看到「运行中」，也不会因为开始/结束各插一行导致步骤重复。
    """
    with _lock, _conn() as c:
        row = c.execute(
            "SELECT id FROM deploy_steps WHERE deploy_id=? AND name=? ORDER BY id DESC LIMIT 1",
            (deploy_id, name),
        ).fetchone()
        if row:
            c.execute(
                "UPDATE deploy_steps SET status=?, started_at=?, finished_at=?, summary=?"
                " WHERE id=?",
                (status, started_at, finished_at, summary, row["id"]),
            )
            return
        c.execute(
            "INSERT INTO deploy_steps(deploy_id, name, status, started_at, finished_at, summary)"
            " VALUES(?,?,?,?,?,?)",
            (deploy_id, name, status, started_at, finished_at, summary),
        )


def list_deploys(limit: int = 50, service: str | None = None,
                 offset: int = 0) -> list[dict[str, Any]]:
    """按开始时间倒序分页。offset 供前端「加载更多」增量追加。"""
    limit = max(1, min(int(limit or 50), 200))
    offset = max(0, int(offset or 0))
    with _lock, _conn() as c:
        if service:
            rows = c.execute(
                "SELECT * FROM deploys WHERE service_name=? ORDER BY started_at DESC"
                " LIMIT ? OFFSET ?",
                (service, limit, offset),
            ).fetchall()
        else:
            rows = c.execute(
                "SELECT * FROM deploys ORDER BY started_at DESC LIMIT ? OFFSET ?",
                (limit, offset),
            ).fetchall()
        return [dict(r) for r in rows]


def get_deploy(deploy_id: str) -> dict[str, Any] | None:
    with _lock, _conn() as c:
        row = c.execute("SELECT * FROM deploys WHERE id=?", (deploy_id,)).fetchone()
        if row is None:
            return None
        data = dict(row)
        steps = c.execute(
            "SELECT * FROM deploy_steps WHERE deploy_id=? ORDER BY id", (deploy_id,)
        ).fetchall()
        data["steps"] = [dict(s) for s in steps]
        return data


def last_deploy(service_name: str) -> dict[str, Any] | None:
    with _lock, _conn() as c:
        row = c.execute(
            "SELECT * FROM deploys WHERE service_name=? ORDER BY started_at DESC LIMIT 1",
            (service_name,),
        ).fetchone()
        return dict(row) if row else None


def last_success_commit(service_name: str, exclude_id: str) -> str | None:
    """上一份成功发布使用的提交，用于判断本次是否拉到了新代码。"""
    with _lock, _conn() as c:
        row = c.execute(
            'SELECT "commit" FROM deploys WHERE service_name=? AND id<>? AND status=\'success\''
            " ORDER BY started_at DESC LIMIT 1",
            (service_name, exclude_id),
        ).fetchone()
        return row["commit"] if row and row["commit"] else None
