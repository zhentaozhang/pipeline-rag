"""P0-4 回归：exchange 的进行中状态必须落库。

现状缺陷（docs/backend-pipeline-audit.md 0.1#4）：
- app/chat/store.py:205-213 start_exchange 不写 turn_status；
- 唯一写入点 :249-253 只有终态 4/3/2。
=> 库里"正在跑"与"进程已崩"完全同形，app/chat/memory.py 的
   `e.turn_status != TURN_RUNNING` 是死条件，也没法做卡死回收。
"""

import pytest

from app.chat.store import ConversationArchiveStore
from app.common.enums import ChatTurnStatus
from tests.fakes import FakeSession as FakeDB


@pytest.mark.asyncio
async def test_start_exchange_marks_turn_running():
    db = FakeDB()
    store = ConversationArchiveStore(db)
    await store.start_exchange(
        exchange_id=42,
        conversation_id="conv-1",
        session_id=1,
        question="问题",
        execution_mode="retrieval",
    )
    assert len(db.added) == 1
    assert db.added[0].turn_status == ChatTurnStatus.RUNNING
    assert db.commits == 1
