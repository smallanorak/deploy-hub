"""本地冒烟测试：对运行中的 uvicorn（默认 127.0.0.1:9900）跑通全链路。

先启动后端：  python -m uvicorn app.main:app --host 127.0.0.1 --port 9900
再执行：      python tests/smoke_test.py

可选环境变量：
  DH_BASE   默认 http://127.0.0.1:9900
  DH_TOKEN  服务端开了鉴权时必填（Bearer）

依赖 config/services.local.yaml 提供 demo-static 自测服务。
"""
from __future__ import annotations

import os
import time

import httpx

BASE = os.environ.get("DH_BASE", "http://127.0.0.1:9900")
TOKEN = os.environ.get("DH_TOKEN", "").strip()
headers = {"Authorization": f"Bearer {TOKEN}"} if TOKEN else {}
client = httpx.Client(base_url=BASE, timeout=30, headers=headers)


def wait_terminal(deploy_id: str, timeout: int = 90) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        r = client.get(f"/api/deploys/{deploy_id}")
        r.raise_for_status()
        row = r.json()
        if row["status"] in ("success", "failed", "cancelled"):
            return row
        time.sleep(0.5)
    raise TimeoutError(f"发布 {deploy_id} 未在 {timeout}s 内结束")


def main() -> None:
    r = client.get("/api/meta")
    r.raise_for_status()
    meta = r.json()
    print("meta:", meta)
    assert meta.get("queue_len") is not None, "meta 缺少 queue_len"

    r = client.get("/api/services")
    r.raise_for_status()
    names = [s["name"] for s in r.json()]
    print("services:", names)
    assert "demo-static" in names, "缺少 demo-static 自测服务，请检查 services.local.yaml"

    # 连续两次发布：第一次入队执行，第二次进队列（不再 409）
    r = client.post("/api/services/demo-static/deploy", json={"reason": "冒烟测试1"})
    assert r.status_code == 202, f"期望 202，实际 {r.status_code}: {r.text}"
    body1 = r.json()
    deploy_id = body1["deploy_id"]
    print("deploy1:", deploy_id, "position:", body1.get("position"), "ahead:", body1.get("ahead"))

    r2 = client.post("/api/services/demo-static/deploy", json={"reason": "冒烟-排队"})
    assert r2.status_code == 202, f"期望 202 入队，实际 {r2.status_code}: {r2.text}"
    deploy_id2 = r2.json()["deploy_id"]
    assert deploy_id2 != deploy_id
    print("deploy2 已入队，position:", r2.json().get("position"))

    rq = client.get("/api/queue")
    rq.raise_for_status()
    print("queue:", rq.json())

    row = wait_terminal(deploy_id)
    print("deploy1 结果:", row["status"], row.get("error"))
    assert row["status"] == "success", f"发布失败: {row.get('error')}"
    assert row.get("artifact"), "成功记录应写入 artifact，供回滚定位"

    r = client.get(f"/api/deploys/{deploy_id}/log")
    r.raise_for_status()
    log_text = r.text
    assert "[build]" in log_text and "[static]" in log_text, log_text
    print("日志行数:", len(log_text.splitlines()))

    row2 = wait_terminal(deploy_id2)
    assert row2["status"] == "success", row2.get("error")
    print("deploy2 结果:", row2["status"])

    # 历史分页
    r = client.get("/api/deploys?limit=10")
    r.raise_for_status()
    rows = r.json()
    assert any(x["id"] == deploy_id for x in rows)
    print("历史记录条数:", len(rows))

    # 版本列表 + 回滚到上一个成功版本
    r = client.get("/api/services/demo-static/releases")
    r.raise_for_status()
    rel = r.json()
    assert rel["rollback_supported"], rel
    targets = [x for x in rel["releases"] if not x["is_current"]]
    # keep_count 很小的服务连发两次后，上一版的版本目录可能已被轮转清理，
    # 这时顺着列表再往前找一个还能回滚的版本，避免冒烟误报。
    rb = None
    target = None
    for cand in targets[:3]:
        r = client.post("/api/services/demo-static/rollback", json={"target": cand["id"]})
        assert r.status_code == 202, f"回滚入队失败 {r.status_code}: {r.text}"
        target = cand["id"]
        rb = wait_terminal(r.json()["deploy_id"])
        if rb["status"] == "success" or "轮转清理" not in str(rb.get("error") or ""):
            break
    if target:
        assert rb["status"] == "success", rb.get("error")
        assert rb["mode"] == "rollback" and rb["parent_id"] == target
        print("回滚结果:", rb["status"], "target:", target)
    else:
        print("只有一个版本，跳过回滚")

    # 未开启自动发布的服务应 404
    r = client.post("/api/hooks/demo-static", json={})
    assert r.status_code in (401, 404), f"期望 401/404，实际 {r.status_code}"

    print("\n=== 冒烟测试全部通过 ===")


if __name__ == "__main__":
    main()