"""本地冒烟测试：对运行中的 uvicorn（默认 127.0.0.1:9900）跑通全链路。

先启动后端：  python -m uvicorn app.main:app --host 127.0.0.1 --port 9900
再执行：      python tests/smoke_test.py
依赖 config/services.local.yaml 提供 demo-static 自测服务。
"""
from __future__ import annotations

import time

import httpx

BASE = "http://127.0.0.1:9900"
client = httpx.Client(base_url=BASE, timeout=30)


def wait_terminal(deploy_id: str, timeout: int = 60) -> dict:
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
    print("meta:", r.json())

    r = client.get("/api/services")
    r.raise_for_status()
    names = [s["name"] for s in r.json()]
    print("services:", names)
    assert "demo-static" in names, "缺少 demo-static 自测服务，请检查 services.local.yaml"

    # 第一次发布
    r = client.post("/api/services/demo-static/deploy", json={"reason": "冒烟测试1"})
    assert r.status_code == 200, r.text
    deploy_id = r.json()["deploy_id"]
    print("deploy1:", deploy_id)

    # 并发第二次应被 409 拒绝
    r2 = client.post("/api/services/demo-static/deploy", json={"reason": "并发测试"})
    assert r2.status_code == 409, f"期望 409，实际 {r2.status_code}: {r2.text}"
    print("并发拒绝 409 OK")

    row = wait_terminal(deploy_id)
    print("deploy1 结果:", row["status"], row.get("error"))
    assert row["status"] == "success", f"发布失败: {row.get('error')}"

    r = client.get(f"/api/deploys/{deploy_id}/log")
    r.raise_for_status()
    log_text = r.text
    assert "[build]" in log_text and "[static]" in log_text, log_text
    print("日志行数:", len(log_text.splitlines()))

    r = client.get("/api/deploys?limit=10")
    r.raise_for_status()
    rows = r.json()
    assert any(x["id"] == deploy_id for x in rows)
    print("历史记录条数:", len(rows))

    # 第二次发布，验证串行
    r = client.post("/api/services/demo-static/deploy", json={"reason": "冒烟测试2"})
    assert r.status_code == 200, r.text
    deploy_id2 = r.json()["deploy_id"]
    row2 = wait_terminal(deploy_id2)
    assert row2["status"] == "success", row2.get("error")
    print("deploy2 结果:", row2["status"])

    print("\n=== 冒烟测试全部通过 ===")


if __name__ == "__main__":
    main()
