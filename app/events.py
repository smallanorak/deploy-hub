"""按 deploy_id 内存广播：runner 写日志/步骤事件，SSE 订阅者消费。"""
from __future__ import annotations

import asyncio
from collections import defaultdict
from typing import Any, AsyncIterator

_subscribers: dict[str, list[asyncio.Queue]] = defaultdict(list)
_lock = asyncio.Lock()


async def subscribe(deploy_id: str) -> asyncio.Queue:
    q: asyncio.Queue = asyncio.Queue(maxsize=1000)
    async with _lock:
        _subscribers[deploy_id].append(q)
    return q


async def unsubscribe(deploy_id: str, q: asyncio.Queue) -> None:
    async with _lock:
        subs = _subscribers.get(deploy_id)
        if subs and q in subs:
            subs.remove(q)
        # 没有订阅者就把 key 一起删掉，避免按 deploy_id 无限增长
        if subs is not None and not subs:
            _subscribers.pop(deploy_id, None)


async def publish(deploy_id: str, event: str, data: Any) -> None:
    async with _lock:
        queues = list(_subscribers.get(deploy_id, []))
    for q in queues:
        try:
            q.put_nowait({"event": event, "data": data})
        except asyncio.QueueFull:
            # 订阅端（浏览器/SSE 连接）读得慢时丢最新事件，绝不阻塞发布流程：
            # 日志已落盘，前端可重新拉全量日志，卡住 runner 才是真故障。
            pass


async def stream(deploy_id: str) -> AsyncIterator[dict[str, Any]]:
    q = await subscribe(deploy_id)
    try:
        while True:
            item = await q.get()
            yield item
            if item["event"] in ("done", "failed"):
                break
    finally:
        await unsubscribe(deploy_id, q)
