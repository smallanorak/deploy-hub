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
        if q in _subscribers.get(deploy_id, []):
            _subscribers[deploy_id].remove(q)


async def publish(deploy_id: str, event: str, data: Any) -> None:
    async with _lock:
        queues = list(_subscribers.get(deploy_id, []))
    for q in queues:
        await q.put({"event": event, "data": data})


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
