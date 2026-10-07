"""Celery worker 的共享事件循环。

Celery prefork 每个子进程一个事件循环，只 stop 不 close：连接池里的 aiomysql/asyncpg
连接始终绑定到同一个循环，避免 "Future attached to a different loop"。

这段逻辑原来长在 app/celery_app.py 里，但消费方是 app/document/tasks/*（8 处）；
celery_app 还要 import document.dlq 注册死信信号，于是 celery_app ↔ document 成了包级环。
把「worker 进程里的循环」这个 infra 原语单独成模块，celery_app 只负责装配。
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable
from typing import TypeVar

__all__ = ["ensure_worker_loop", "run_async"]

_T = TypeVar("_T")

_worker_loop: asyncio.AbstractEventLoop | None = None


def ensure_worker_loop() -> asyncio.AbstractEventLoop:
    """获取或创建 worker 进程的共享事件循环。"""
    global _worker_loop
    if _worker_loop is None or _worker_loop.is_closed():
        _worker_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(_worker_loop)
    return _worker_loop


def run_async(coro: Awaitable[_T]) -> _T:
    """在共享事件循环中运行协程，阻塞等待并返回结果。

    复用同一个事件循环，避免连接池 Future 跨循环失效。
    ensure_worker_loop() 已兜底 is_closed() 重建，无需 try/except。
    """
    loop = ensure_worker_loop()
    return loop.run_until_complete(coro)
