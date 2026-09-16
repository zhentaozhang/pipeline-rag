"""SSE 心跳（S13）：注释帧保活，但不能污染断线续传的事件序号。

背景：`frontend/src/lib/api/chat-stream.ts` 用 `consumed += 1` 统计已消费事件数，
重连时把它当作 `?resume=N` 传给服务端，服务端 `lrange(key, N, -1)` 按 **Redis 缓冲中的
业务事件** 下标重放。因此心跳帧必须满足两个条件：

1. 不写入 `_append_event` 缓冲（否则重放下标错位，客户端会漏事件或重看事件）；
2. 是可被 SSE 规范忽略的注释帧（`: ...`），而不是 `data:` 事件（否则 `consumed` 虚增）。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from collections.abc import AsyncIterator


def _frame(kind: str, content: str = "") -> str:
    return f'data: {{"type":"{kind}","content":"{content}"}}\n\n'


async def _slow_source(delay: float, count: int) -> AsyncIterator[str]:
    for i in range(count):
        await asyncio.sleep(delay)
        yield _frame("text", str(i))


async def test_heartbeat_frames_emitted_while_source_idle() -> None:
    from app.api.chat_stream import _HEARTBEAT_FRAME, _with_heartbeat

    out = [chunk async for chunk in _with_heartbeat(_slow_source(0.12, 2), interval=0.02)]

    assert _HEARTBEAT_FRAME in out, "源空闲超过间隔时必须发出注释帧"
    # 业务事件顺序与内容不得被心跳打乱
    business = [c for c in out if c != _HEARTBEAT_FRAME]
    assert business == [_frame("text", "0"), _frame("text", "1")]
    assert all(c == _HEARTBEAT_FRAME or c.startswith('data: {"type"') for c in out)


async def test_heartbeat_disabled_when_interval_not_positive() -> None:
    from app.api.chat_stream import _HEARTBEAT_FRAME, _with_heartbeat

    out = [chunk async for chunk in _with_heartbeat(_slow_source(0.02, 3), interval=0)]

    assert _HEARTBEAT_FRAME not in out
    assert len(out) == 3


async def test_heartbeat_propagates_source_error() -> None:
    from app.api.chat_stream import _with_heartbeat

    async def _boom() -> AsyncIterator[str]:
        yield _frame("text", "first")
        raise RuntimeError("upstream exploded")

    received: list[str] = []
    with pytest.raises(RuntimeError, match="upstream exploded"):
        async for chunk in _with_heartbeat(_boom(), interval=0.05):
            received.append(chunk)

    assert received == [_frame("text", "first")], "错误之前的业务事件必须已经交付"


async def test_heartbeat_frames_are_not_written_to_resume_buffer() -> None:
    """端到端：心跳只能出现在响应里，绝不能进入 Redis 缓冲。"""
    from app.api import chat_stream as module
    from app.contracts.conversation import ChatRequest as _ChatRequest

    appended: list[str] = []

    async def _record(cid: str, raw: str, tenant_id: str) -> None:
        appended.append(raw)

    class _FakeService:
        def __init__(self, _db: object) -> None:
            pass

        async def stream(self, *_a: object, **_k: object) -> AsyncIterator[str]:
            yield _frame("text", "a")
            await asyncio.sleep(0.15)
            yield _frame("done")

    class _FakeRequest:
        state = SimpleNamespace(app_trace_id="trace-1")

    class _FakeIdentity:
        tenant_id = "default"

    interval = 0.02
    mp = pytest.MonkeyPatch()
    mp.setattr(module, "_append_event", _record)
    mp.setattr(
        module,
        "get_settings",
        lambda: SimpleNamespace(rag=SimpleNamespace(sse_heartbeat_seconds=interval)),
    )
    mp.setattr("app.chat.service.BusinessChatService", _FakeService)
    mp.setattr("app.chat.access.assert_stream_session_access", _noop_access)
    try:
        response = await module.chat_stream(
            request=_ChatRequest(question="q", conversationId="cid-1"),
            fastapi_req=_FakeRequest(),
            db=None,
            resume=0,
            identity=_FakeIdentity(),  # type: ignore[arg-type]
        )
        chunks = [chunk async for chunk in response.body_iterator]
    finally:
        mp.undo()

    assert module._HEARTBEAT_FRAME in chunks, "响应里应有心跳"
    assert appended == [_frame("text", "a"), _frame("done")], "心跳不得写入续传缓冲"
    assert response.media_type == "text/event-stream"


async def _noop_access(*_a: object, **_k: object) -> None:
    return None
