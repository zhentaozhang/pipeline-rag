"""后台任务引用托管：spawn_background 持有强引用并统一记录未捕获异常。

只用于 fire-and-forget；弱引用陷阱见 docs/engineering-notes.md「app/common/background.py」。
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from typing import Any

import structlog

logger = structlog.get_logger(__name__)

_background_tasks: set[asyncio.Task[Any]] = set()


def _on_done(task: asyncio.Task[Any]) -> None:
    _background_tasks.discard(task)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.error(
            "background_task.failed",
            task=task.get_name(),
            error=str(exc),
            exc_info=exc,
        )


def spawn_background(
    factory: Callable[[], Coroutine[Any, Any, Any]], *, name: str | None = None
) -> asyncio.Task[Any]:
    """创建后台任务并持有强引用直到完成。

    接收协程工厂而非协程对象，避免无事件循环时留下 never awaited 的协程；没有运行中的 loop 时
    抛 RuntimeError，由调用方决定是否忽略。理由见 docs/engineering-notes.md「app/common/background.py」。"""
    # 先确认有运行中的 loop，再构造协程：反过来的话 create_task 抛 RuntimeError 时
    # 协程对象已经存在且无人 await，CPython 会在 GC 时报 "never awaited"。
    asyncio.get_running_loop()
    task = asyncio.create_task(factory(), name=name)
    _background_tasks.add(task)
    task.add_done_callback(_on_done)
    return task


async def drain_background(timeout: float = 5.0, *, cancel_remaining: bool = True) -> None:
    """等待所有后台任务结束（测试/优雅关闭用）

    超时后不再空等：默认把剩余任务 cancel 掉再短暂收尾，并记录**取消前**的数量。
    之前用 `wait_for(gather(...))`，超时会隐式 cancel 所有任务，但 warning 里读的是
    cancel 之后已经被 done-callback 移除的集合，所以永远打印 `pending=0`——
    看起来"没有任务被丢弃"，实际全被取消了。
    """
    if not _background_tasks:
        return
    pending = list(_background_tasks)
    _, still_running = await asyncio.wait(pending, timeout=timeout)
    if not still_running:
        return

    logger.warning("background_task.drain_timeout", pending=len(still_running), timeout=timeout)
    if not cancel_remaining:
        return
    for task in still_running:
        task.cancel()
    await asyncio.wait(still_running, timeout=min(timeout, 1.0))


def pending_count() -> int:
    return len(_background_tasks)
