"""CAS 冲突回归：版本冲突不得静默丢弃整批对话。

历史缺陷（docs/backend-pipeline-audit.md 0.1#5）：旧实现 rowcount==0 时只记一条 info 就
return，该批对话永不再进摘要（covered_exchange_id 不推进），无指标、无重试、无补偿扫描。
现在由 app/chat/compaction.py 的 ConversationCompactor 承担：有限重试，耗尽抛 CompactionConflict。
"""

from types import SimpleNamespace

import pytest
from sqlalchemy.sql.dml import Update

from app.chat.compaction import CompactionConflict, ConversationCompactor


def _exchange(eid: int) -> SimpleNamespace:
    return SimpleNamespace(id=eid, question=f"问题{eid}", answer=f"回答{eid}", turn_status=2)


class _Scalars:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows


class _Result:
    def __init__(self, rows=None, scalar=None, rowcount=1):
        self._rows = rows or []
        self._scalar = scalar
        self.rowcount = rowcount

    def scalar_one_or_none(self):
        return self._scalar

    def scalars(self):
        return _Scalars(self._rows)


class SeqSession:
    """update_rowcounts 依次出栈，模拟「冲突一次后成功」。"""

    def __init__(self, mem, exchanges, update_rowcounts):
        self.mem = mem
        self.exchanges = exchanges
        self.update_rowcounts = list(update_rowcounts)
        self.update_calls = 0
        self.committed = 0
        self.rollbacks = 0
        self.added = []

    async def execute(self, stmt):
        if isinstance(stmt, Update):
            self.update_calls += 1
            rowcount = self.update_rowcounts.pop(0) if self.update_rowcounts else 0
            return _Result(rowcount=rowcount)
        table_name = ""
        get_final = getattr(stmt, "get_final_froms", None)
        if get_final is not None:
            froms = get_final()
            if froms:
                table_name = getattr(froms[0], "name", "")
        if "memory" in table_name:
            return _Result(scalar=self.mem)
        return _Result(rows=self.exchanges)

    def add(self, obj):
        self.added.append(obj)

    async def commit(self):
        self.committed += 1

    async def rollback(self):
        self.rollbacks += 1


def _mem(summary_version: int = 3) -> SimpleNamespace:
    return SimpleNamespace(
        conversation_id="conv-1",
        summary_version=summary_version,
        summary_json='{"summary": "已有摘要"}',
        summary_text="已有摘要",
        covered_exchange_id=0,
    )


@pytest.mark.asyncio
async def test_cas_conflict_then_success_still_writes(fake_llm, monkeypatch):
    """冲突一次后重试应成功写入，批次不被丢弃。"""
    monkeypatch.setattr("app.chat.compaction.settings.memory.window_size", 50)
    fake_llm.queue_json({"summary": "合并后摘要"})
    db = SeqSession(_mem(), [_exchange(i) for i in range(1, 56)], update_rowcounts=[0, 1])

    await ConversationCompactor(use_llm=True).compact("conv-1", db)

    assert db.update_calls == 2, "CAS 冲突后必须重试"
    assert db.committed == 1, "重试成功后必须提交"


@pytest.mark.asyncio
async def test_cas_conflict_exhausted_raises_retryable_error(fake_llm, monkeypatch):
    """持续冲突应抛可重试异常（交给 Celery retry），而不是静默 return。"""
    monkeypatch.setattr("app.chat.compaction.settings.memory.window_size", 50)
    fake_llm.queue_json({"summary": "合并后摘要"})
    db = SeqSession(_mem(), [_exchange(i) for i in range(1, 56)], update_rowcounts=[0, 0, 0, 0])

    with pytest.raises(CompactionConflict):
        await ConversationCompactor().compact("conv-1", db)

    assert db.committed == 0, "全部冲突时不应提交"
