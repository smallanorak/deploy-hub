"""SQLite 发布记录：deploys 主表 + deploy_steps 步骤表 + audit_log 审计表。

日志全文不落库，写 data/logs/<deploy_id>.log；库里只存摘要与状态。
"""
from __future__ import annotations

import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .settings import settings

_lock = threading.Lock()
_db_path = settings.data_dir / "deploys.db"

# 新增列统一走这里：SQLite 不支持 ADD COLUMN IF NOT EXISTS，只能先查 PRAGMA
_EXTRA_COLS = {
    "branch": "TEXT",
    "trigger_actor": "TEXT",
    "mode": "TEXT",
    "parent_id": "TEXT",
    "queued_at": "TEXT",
    "artifact": "TEXT",
}


class _ClosingConnection(sqlite3.Connection):
    """让 `with _conn() as c:` 在提交/回滚后顺带关闭连接，避免每次调用都留一个未关闭的 sqlite 句柄。"""

    def __exit__(self, exc_type, exc, tb):
        try:
            return super().__exit__(exc_type, exc, tb)
        finally:
            self.close()


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(_db_path, check_same_thread=False, timeout=10, factory=_ClosingConnection)
    conn.row_factory = sqlite3.Row
    # WAL：发布线程写日志/步骤的同时接口在查列表，读写不互相阻塞；
    # busy_timeout 兜住极短的重叠写，避免偶发 "database is locked"
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def ping() -> None:
    """一次最便宜的读写探测，供 /healthz 判断数据库是否可用。"""
    with _conn() as c:
        c.execute("SELECT 1").fetchone()


def conn() -> sqlite3.Connection:
    """给同库的其它表（用户、会话）复用同一套连接参数与 WAL 设置。"""
    return _conn()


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
            CREATE TABLE IF NOT EXISTS audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                at TEXT NOT NULL,
                actor TEXT,
                action TEXT NOT NULL,
                target TEXT,
                detail TEXT,
                ip TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_deploys_service ON deploys(service_name);
            CREATE INDEX IF NOT EXISTS idx_deploys_started ON deploys(started_at DESC);
            CREATE INDEX IF NOT EXISTS idx_audit_at ON audit_log(at DESC);
            """
        )
        cols = {r["name"] for r in c.execute("PRAGMA table_info(deploys)").fetchall()}
        for name, ddl in _EXTRA_COLS.items():
            if name not in cols:
                c.execute(f"ALTER TABLE deploys ADD COLUMN {name} {ddl}")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def log_path(deploy_id: str) -> Path:
    return settings.data_dir / "logs" / f"{deploy_id}.log"


def create_deploy(deploy_id: str, service_name: str, trigger: str,
                  branch: str | None = None, status: str = "running",
                  actor: str | None = None, mode: str = "deploy",
                  parent_id: str | None = None, commit: str | None = None) -> None:
    """落一条发布记录。

    status="queued" 时 started_at 留空，真正的开始时间在轮到它执行时再写，
    这样"排队等了多久"和"跑了多久"是两件事。

    commit 在入队时就写入：webhook 去重靠它判断「这个提交是不是已经排过了」，
    等执行完再写就来不及了。
    """
    started = None if status == "queued" else now_iso()
    queued = now_iso() if status == "queued" else None
    with _lock, _conn() as c:
        c.execute(
            "INSERT INTO deploys(id, service_name, trigger, branch, status, started_at,"
            ' queued_at, log_path, trigger_actor, mode, parent_id, "commit")'
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (deploy_id, service_name, trigger, branch, status, started,
             queued, str(log_path(deploy_id)), actor, mode, parent_id, commit or None),
        )


def set_running(deploy_id: str) -> None:
    with _lock, _conn() as c:
        c.execute("UPDATE deploys SET status='running', started_at=? WHERE id=?",
                  (now_iso(), deploy_id))


def set_artifact(deploy_id: str, artifact: str | None) -> None:
    """记录本次产物标识（jar/static 的版本目录名 / docker 镜像引用），供回滚定位。"""
    if not artifact:
        return
    with _lock, _conn() as c:
        c.execute("UPDATE deploys SET artifact=? WHERE id=?", (artifact, deploy_id))


def finish_deploy(deploy_id: str, status: str, commit: str | None,
                  duration_ms: int | None, error: str | None) -> None:
    with _lock, _conn() as c:
        c.execute(
            'UPDATE deploys SET status=?, "commit"=?, finished_at=?, duration_ms=?, error=?'
            " WHERE id=?",
            (status, commit, now_iso(), duration_ms, error, deploy_id),
        )


def recover_interrupted() -> int:
    """进程重启后，队列在内存里已经没了：把残留的 running/queued 标成失败。

    不这么做，界面上会永远挂着一个「进行中」的僵尸任务，取消按钮也点不动。
    返回被收尾的条数。
    """
    with _lock, _conn() as c:
        rows = c.execute(
            "SELECT id FROM deploys WHERE status IN ('running','queued')").fetchall()
        for row in rows:
            c.execute(
                "UPDATE deploys SET status='failed', finished_at=?, error=?"
                " WHERE id=?",
                (now_iso(), "服务重启导致任务中断，请重新发布", row["id"]),
            )
            c.execute(
                "UPDATE deploy_steps SET status='failed', finished_at=?, summary=?"
                " WHERE deploy_id=? AND status='running'",
                (now_iso(), "服务重启导致任务中断", row["id"]),
            )
        return len(rows)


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
                 offset: int = 0, status: str | None = None,
                 q: str | None = None, since: str | None = None,
                 until: str | None = None) -> list[dict[str, Any]]:
    """按开始时间倒序分页。offset 供前端「加载更多」增量追加。

    status 过滤成功/失败/进行中；q 按 commit 前缀、触发方式、操作人模糊匹配，
    排查「某个提交有没有发出去」时不必翻几十页。since/until 是 ISO 时间字符串，
    闭区间，用来做「今天 / 近 7 天」这类时间范围筛选。
    """
    limit = max(1, min(int(limit or 50), 200))
    offset = max(0, int(offset or 0))
    where: list[str] = []
    args: list[Any] = []
    if service:
        where.append("service_name=?")
        args.append(service)
    if status in ("queued", "running", "success", "failed", "cancelled"):
        where.append("status=?")
        args.append(status)
    if q:
        like = f"%{str(q).strip()}%"
        where.append('("commit" LIKE ? OR trigger LIKE ? OR trigger_actor LIKE ?'
                     " OR service_name LIKE ?)")
        args.extend([like, like, like, like])
    if since:
        # 统一交给 SQLite 的 datetime() 解析：库里是 UTC 带 +00:00，前端传的是带 Z/偏移的 ISO，
        # 两边都归一成 UTC 秒级再比，避免"今天"被时区错开 8 小时
        where.append("datetime(COALESCE(started_at, queued_at)) >= datetime(?)")
        args.append(str(since))
    if until:
        where.append("datetime(COALESCE(started_at, queued_at)) <= datetime(?)")
        args.append(str(until))
    sql = "SELECT * FROM deploys"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY COALESCE(started_at, queued_at) DESC LIMIT ? OFFSET ?"
    args.extend([limit, offset])
    with _lock, _conn() as c:
        return [dict(r) for r in c.execute(sql, args).fetchall()]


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
            "SELECT * FROM deploys WHERE service_name=? AND status<>'queued'"
            " ORDER BY COALESCE(started_at, queued_at) DESC LIMIT 1",
            (service_name,),
        ).fetchone()
        return dict(row) if row else None


def last_success_commit(service_name: str, exclude_id: str) -> str | None:
    """上一份成功发布使用的提交，用于判断本次是否拉到了新代码。"""
    with _lock, _conn() as c:
        row = c.execute(
            'SELECT "commit" FROM deploys WHERE service_name=? AND id<>? AND status=\'success\''
            " ORDER BY COALESCE(started_at, queued_at) DESC LIMIT 1",
            (service_name, exclude_id),
        ).fetchone()
        return row["commit"] if row and row["commit"] else None


def recent_deploy_by_commit(service_name: str, commit: str) -> dict[str, Any] | None:
    """同服务同 commit 的最近一条发布，用于 webhook 去重。"""
    if not commit:
        return None
    with _lock, _conn() as c:
        row = c.execute(
            'SELECT * FROM deploys WHERE service_name=? AND "commit"=?'
            " ORDER BY COALESCE(started_at, queued_at) DESC LIMIT 1",
            (service_name, commit),
        ).fetchone()
        return dict(row) if row else None


def current_release(service_name: str) -> dict[str, Any] | None:
    """线上当前跑着的那一版：最近一次成功发布（含回滚）。

    失败的发布不会改变线上版本，所以不参与判断。
    """
    with _lock, _conn() as c:
        row = c.execute(
            "SELECT * FROM deploys WHERE service_name=? AND status='success'"
            " ORDER BY COALESCE(finished_at, started_at) DESC LIMIT 1",
            (service_name,),
        ).fetchone()
        return dict(row) if row else None


def recent_durations(service_name: str, limit: int = 5) -> list[int]:
    """最近 N 次成功发布的耗时，用于给"这次算不算慢"一个参照。"""
    with _lock, _conn() as c:
        rows = c.execute(
            "SELECT duration_ms FROM deploys WHERE service_name=? AND status='success'"
            " AND duration_ms IS NOT NULL"
            " ORDER BY COALESCE(finished_at, started_at) DESC LIMIT ?",
            (service_name, max(1, int(limit))),
        ).fetchall()
        return [int(r["duration_ms"]) for r in rows if r["duration_ms"]]


def recent_statuses(service_name: str, limit: int = 10) -> list[dict[str, Any]]:
    """卡片上的最近 N 次发布结果小方块（GHA 风格），只取渲染必需的字段。"""
    with _lock, _conn() as c:
        rows = c.execute(
            "SELECT id, status, \"commit\", duration_ms, COALESCE(finished_at, started_at, queued_at) AS ts"
            " FROM deploys WHERE service_name=? AND status<>'queued'"
            " ORDER BY ts DESC LIMIT ?",
            (service_name, max(1, int(limit))),
        ).fetchall()
        return [dict(r) for r in rows]


def count_status_since(status: str, since_iso: str) -> int:
    """某个时间点之后指定状态的数量，概览条「24h 失败 N」用。"""
    with _lock, _conn() as c:
        row = c.execute(
            "SELECT COUNT(*) AS n FROM deploys WHERE status=? AND COALESCE(started_at, queued_at) >= ?",
            (status, since_iso),
        ).fetchone()
        return int(row["n"]) if row else 0


def active_deploy_for(service_name: str) -> dict[str, Any] | None:
    """该服务当前排队/运行中的记录（用于 webhook 去重与队列显示）。"""
    with _lock, _conn() as c:
        row = c.execute(
            "SELECT * FROM deploys WHERE service_name=? AND status IN ('queued','running')"
            " ORDER BY COALESCE(started_at, queued_at) DESC LIMIT 1",
            (service_name,),
        ).fetchone()
        return dict(row) if row else None


def last_success_deploy(service_name: str, exclude_id: str = "") -> dict[str, Any] | None:
    with _lock, _conn() as c:
        row = c.execute(
            "SELECT * FROM deploys WHERE service_name=? AND status='success' AND id<>?"
            " ORDER BY COALESCE(started_at, queued_at) DESC LIMIT 1",
            (service_name, exclude_id),
        ).fetchone()
        return dict(row) if row else None


def success_deploys(service_name: str, limit: int = 20) -> list[dict[str, Any]]:
    """可回滚目标列表：成功过、且有产物标识的记录。"""
    with _lock, _conn() as c:
        rows = c.execute(
            'SELECT id, service_name, "commit", branch, started_at, finished_at,'
            " duration_ms, artifact, mode FROM deploys"
            " WHERE service_name=? AND status='success' AND artifact IS NOT NULL"
            " ORDER BY COALESCE(started_at, queued_at) DESC LIMIT ?",
            (service_name, max(1, min(int(limit or 20), 100))),
        ).fetchall()
        return [dict(r) for r in rows]


# ---------------- 指标 ----------------

def _percentile(values: list[int], pct: float) -> int:
    """最近秩法取分位数，样本少时也能给出一个稳定值。"""
    if not values:
        return 0
    data = sorted(values)
    idx = int(round((len(data) - 1) * pct))
    return int(data[max(0, min(idx, len(data) - 1))])


def metrics_since(since_iso: str) -> dict[str, Any]:
    """窗口内已结束发布（成功/失败）的成绩：次数、成功率、P50/P95 耗时。

    只统计跑完的任务——排队中和正在跑的没有 duration，算进去会把耗时拉低。
    """
    with _lock, _conn() as c:
        rows = c.execute(
            "SELECT service_name, status, duration_ms FROM deploys"
            " WHERE status IN ('success','failed')"
            " AND datetime(COALESCE(started_at, queued_at)) >= datetime(?)",
            (since_iso,),
        ).fetchall()

    buckets: dict[str, dict[str, Any]] = {}
    for r in rows:
        b = buckets.setdefault(r["service_name"], {"success": 0, "failed": 0, "durations": []})
        b[r["status"]] += 1
        if r["status"] == "success" and r["duration_ms"]:
            b["durations"].append(int(r["duration_ms"]))

    services: dict[str, dict[str, Any]] = {}
    total_success = total_failed = 0
    all_durations: list[int] = []
    for name, b in buckets.items():
        done = b["success"] + b["failed"]
        total_success += b["success"]
        total_failed += b["failed"]
        all_durations.extend(b["durations"])
        services[name] = {
            "total": done,
            "success": b["success"],
            "failed": b["failed"],
            "success_rate": round(b["success"] * 100.0 / done, 1) if done else None,
            "p50_ms": _percentile(b["durations"], 0.5),
            "p95_ms": _percentile(b["durations"], 0.95),
        }

    done = total_success + total_failed
    return {
        "total": done,
        "success": total_success,
        "failed": total_failed,
        "success_rate": round(total_success * 100.0 / done, 1) if done else None,
        "p50_ms": _percentile(all_durations, 0.5),
        "p95_ms": _percentile(all_durations, 0.95),
        "services": services,
    }


# ---------------- 审计 ----------------

def add_audit(actor: str, action: str, target: str = "", detail: str = "",
              ip: str = "") -> None:
    with _lock, _conn() as c:
        c.execute(
            "INSERT INTO audit_log(at, actor, action, target, detail, ip) VALUES(?,?,?,?,?,?)",
            (now_iso(), actor or "anonymous", action, target, detail[:1000], ip),
        )


def list_audit(limit: int = 50, offset: int = 0, actor: str | None = None,
               action: str | None = None) -> list[dict[str, Any]]:
    limit = max(1, min(int(limit or 50), 200))
    offset = max(0, int(offset or 0))
    where, args = [], []
    if actor:
        where.append("actor=?")
        args.append(actor)
    if action:
        where.append("action=?")
        args.append(action)
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    with _lock, _conn() as c:
        rows = c.execute(
            f"SELECT * FROM audit_log{clause} ORDER BY id DESC LIMIT ? OFFSET ?",
            (*args, limit, offset),
        ).fetchall()
        return [dict(r) for r in rows]


def prune_audit(keep_days: int = 90, keep_min: int = 2000) -> int:
    """和日志同一策略：超过保留天数、且总量超过下限的部分才删。"""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=max(1, keep_days))).isoformat(
        timespec="seconds")
    with _lock, _conn() as c:
        total = c.execute("SELECT COUNT(*) AS n FROM audit_log").fetchone()["n"]
        if total <= keep_min:
            return 0
        cur = c.execute(
            "DELETE FROM audit_log WHERE at < ? AND id NOT IN"
            " (SELECT id FROM audit_log ORDER BY id DESC LIMIT ?)",
            (cutoff, keep_min),
        )
        return cur.rowcount or 0