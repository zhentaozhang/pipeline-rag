"""B2-1：降级轮次不得写长期记忆。

原状：finalize_stream 只看 turn_status==2 就 memory_service.save，
于是"多源分解失败/子任务拓扑成环"这类没产出有效回答的轮次会进记忆，
下一轮把它当事实依据（垃圾进记忆）。
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from app.chat.service_finalizer import finalize_stream
from app.chat.state_machine import ConversationState
from tests.fakes import FakeSession as _FakeDB


class _FakeCounter:
    def __init__(self) -> None:
        self.reasons: list[dict] = []

    def labels(self, **kwargs):
        self.reasons.append(dict(kwargs))
        return self

    def inc(self, _n: int = 1) -> None:
        return None


class _FakeLease:
    released = 0

    async def release(self) -> None:
        type(self).released += 1


class _FakeArchive:
    def __init__(self) -> None:
        self.completed: list[dict] = []

    async def complete_exchange(self, **kwargs) -> None:
        self.completed.append(kwargs)

    async def get_session_title(self, conversation_id: str):
        return "标题"


class _FakeMemory:
    def __init__(self) -> None:
        self.saved: list[dict] = []

    async def save(self, **kwargs) -> None:
        self.saved.append(kwargs)


def _state() -> SimpleNamespace:
    return SimpleNamespace(
        full_answer=["答案"],
        turn_failed=False,
        turn_stopped=False,
        last_error_message="",
        collected_references=None,
        collected_recommendations=None,
    )


def _task(degraded: bool) -> SimpleNamespace:
    sm = SimpleNamespace(state=ConversationState.COMPLETED)
    sm.transition = lambda *a, **k: None
    return SimpleNamespace(
        sm=sm,
        start_time=datetime.now(UTC),
        conversation_id="c-1",
        degraded=degraded,
        degradation_reasons=["parallel_plans_missing"] if degraded else [],
        thinking_steps=[],
        used_tools=[],
        first_response_time_ms=10,
        total_tokens=1,
        prompt_tokens=1,
        completion_tokens=0,
        tokens_used=1,
        tracer=None,
        debug_trace=None,
        finalized=False,
        finalize=lambda: None,
    )


async def _run(task, monkeypatch) -> tuple[_FakeMemory, list[dict]]:
    fake = _FakeCounter()
    monkeypatch.setattr("app.observability.metrics.DEGRADATION_TOTAL", fake)
    memory = _FakeMemory()
    await finalize_stream(
        db=_FakeDB(),
        task=task,
        plan=None,
        question="q",
        conversation_id="c-1",
        temp_exchange_id=7,
        state=_state(),
        acquired=False,
        lease_mgr=_FakeLease(),
        memory_service=memory,
        archive_store=_FakeArchive(),
        session=None,
    )
    return memory, fake.reasons


@pytest.mark.asyncio
async def test_degraded_turn_is_not_saved_to_memory(monkeypatch) -> None:
    memory, reasons = await _run(_task(degraded=True), monkeypatch)

    assert memory.saved == []
    assert {"reason": "memory_skipped_degraded"} in reasons


@pytest.mark.asyncio
async def test_normal_turn_is_saved_to_memory(monkeypatch) -> None:
    memory, reasons = await _run(_task(degraded=False), monkeypatch)

    assert len(memory.saved) == 1
    assert {"reason": "memory_skipped_degraded"} not in reasons
