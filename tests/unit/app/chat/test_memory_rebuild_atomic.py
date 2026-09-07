"""B0-1: rebuild_summary 必须是「先算后写」的事务语义。

历史缺陷：旧实现先 delete_memory()（自带 commit）再压缩，压缩失败时旧摘要已被物理删除，
无快照可回滚。现在 rebuild_summary 只在同一事务里 delete + 重建，任一步失败就整体回滚。
"""

from __future__ import annotations

import pytest

from app.chat.memory_service import PersistentConversationMemoryService
from tests.fakes import FakeSession as _FakeDB


class _BoomCompactor:
    calls = 0

    def __init__(self, *args, **kwargs) -> None:
        pass

    async def compact(self, conversation_id, db, known_exchange_id=None):
        _BoomCompactor.calls += 1
        raise RuntimeError("model down")


class _OkCompactor:
    calls = 0

    def __init__(self, *args, **kwargs) -> None:
        pass

    async def compact(self, conversation_id, db, known_exchange_id=None):
        _OkCompactor.calls += 1
        return 1


@pytest.mark.asyncio
async def test_rebuild_rolls_back_and_keeps_old_summary_when_compact_fails(monkeypatch):
    monkeypatch.setattr("app.chat.compaction.ConversationCompactor", _BoomCompactor)
    _BoomCompactor.calls = 0
    db = _FakeDB()
    service = PersistentConversationMemoryService(db, strategy_name="summary_compression")

    with pytest.raises(RuntimeError):
        await service.rebuild_summary("conv-1")

    # 删除语句必须在同一事务里执行，但绝不能先提交
    assert db.executed, "旧摘要删除语句应已发出"
    assert db.commits == 0, "压缩失败前不得提交删除"
    assert db.rollbacks == 1, "失败必须回滚，保留旧摘要"
    assert _BoomCompactor.calls == 1


@pytest.mark.asyncio
async def test_rebuild_commits_only_after_successful_compact(monkeypatch):
    monkeypatch.setattr("app.chat.compaction.ConversationCompactor", _OkCompactor)
    _OkCompactor.calls = 0
    db = _FakeDB()
    service = PersistentConversationMemoryService(db, strategy_name="summary_compression")

    await service.rebuild_summary("conv-1")

    assert _OkCompactor.calls == 1
    assert db.rollbacks == 0
    assert db.commits >= 1
