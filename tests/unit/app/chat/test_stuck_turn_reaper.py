"""P0-4：僵尸轮次回收器（reaper）测试。

覆盖三点：
1. 只把「RUNNING 且创建时间早于 cutoff」的轮次改成 FAILED，并写失败原因；
2. 无命中时也要提交（case 不变），返回值 0；
3. Celery 任务用 MEMORY_STUCK_TURN_TIMEOUT_MINUTES 作为阈值。
"""

from __future__ import annotations

from datetime import datetime

import pytest
from sqlalchemy import Update

import app.chat.reaper as reaper
from app.common.enums import ChatTurnStatus


class _Result:
    def __init__(self, rowcount: int) -> None:
        self.rowcount = rowcount


class FakeDB:
    def __init__(self, rowcount: int = 0) -> None:
        self.rowcount = rowcount
        self.statements: list[object] = []
        self.commits = 0

    async def execute(self, stmt: object) -> _Result:
        self.statements.append(stmt)
        return _Result(self.rowcount)

    async def commit(self) -> None:
        self.commits += 1


@pytest.mark.asyncio
async def test_reap_marks_stuck_running_turns_failed() -> None:
    db = FakeDB(rowcount=3)

    reaped = await reaper.reap_stuck_turns(db, older_than_minutes=15)

    assert reaped == 3
    assert db.commits == 1
    assert len(db.statements) == 1
    stmt = db.statements[0]
    assert isinstance(stmt, Update)

    params = stmt.compile().params
    values = list(params.values())
    # 目标态 FAILED、筛选态 RUNNING
    assert ChatTurnStatus.FAILED in values
    assert ChatTurnStatus.RUNNING in values
    # cutoff 是 datetime
    assert any(isinstance(v, datetime) for v in values)
    # 只动 exchange 表
    assert "pipeline_rag_chat_exchange" in str(stmt)


@pytest.mark.asyncio
async def test_reap_returns_zero_when_nothing_stuck() -> None:
    db = FakeDB(rowcount=0)

    reaped = await reaper.reap_stuck_turns(db)

    assert reaped == 0
    assert db.commits == 1


class _FakeSession:
    async def __aenter__(self) -> object:
        return object()

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _FakeFactory:
    def __call__(self) -> _FakeSession:
        return _FakeSession()


def test_reap_task_uses_configured_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.chat.tasks as chat_tasks
    from app.config import get_settings

    settings = get_settings()
    monkeypatch.setattr(settings.memory, "stuck_turn_timeout_minutes", 7, raising=False)
    monkeypatch.setattr(reaper, "reap_stuck_turns", _fake_reap)
    monkeypatch.setattr("app.db.session.get_session_factory", lambda: _FakeFactory())

    out = chat_tasks.task_reap_stuck_turns.run()

    assert captured_minutes == [7]
    assert out == {"status": "ok", "reaped": 5}


captured_minutes: list[int] = []


async def _fake_reap(db: object, *, older_than_minutes: int = 30) -> int:
    captured_minutes.append(older_than_minutes)
    return 5
