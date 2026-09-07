"""B0-4：worker 崩溃留下的 NEW/RUNNING 任务行必须被关闭，否则文档永久不可删除。

历史缺陷：record_task 建行（NEW=1/RUNNING=2），worker 被 OOM/SIGKILL 掉后行永远停在
RUNNING；delete_document 用 get_active_task_count 统计 NEW/RUNNING => 文档永久拒绝删除，
而 cleanup_orphan_documents 只收敛 Document 表，从不关闭任务行。
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from typing import Any

from app.common.enums import DocumentTaskStatusEnum
from app.common.timeutil import utc_now_naive
from tests.fakes import FakeSession as _FakeSession


def _flat_params(params: dict[str, Any]) -> list[Any]:
    out: list[Any] = []
    for value in params.values():
        if isinstance(value, (list, tuple)):
            out.extend(value)
        else:
            out.append(value)
    return out


def test_stale_task_row_stmt_only_targets_in_progress_and_timed_out_rows() -> None:
    """只更新 status in (NEW=1, RUNNING=2) 且 updated_at < cutoff 的行，写失败终态 + 说明"""
    from app.document.tasks import _stale_task_row_stmt

    cutoff = utc_now_naive() - timedelta(hours=2)
    stmt = _stale_task_row_stmt(cutoff)

    sql = str(stmt).lower()
    assert sql.lstrip().startswith("update")
    assert "document_task" in sql
    assert "status in" in sql
    assert "updated_at <" in sql

    params = stmt.compile().params
    listed = [v for v in params.values() if isinstance(v, (list, tuple))]
    assert any(list(v) == [1, 2] for v in listed), f"状态过滤必须是 NEW/RUNNING，实际 {listed}"
    values = _flat_params(params)
    assert DocumentTaskStatusEnum.FAILED.value in values, "必须置为失败终态"
    assert any(isinstance(v, datetime) for v in values), "必须写入终态时间/截止时间参数"
    assert any(isinstance(v, str) and "失败" in v for v in values), "必须写清失败原因说明"


async def test_close_stale_task_rows_executes_update_and_returns_rowcount() -> None:
    from app.document.tasks import _close_stale_task_rows

    db = _FakeSession(rowcount=3)
    cutoff = utc_now_naive() - timedelta(hours=2)

    closed = await _close_stale_task_rows(db, cutoff)

    assert len(db.executed) == 1
    assert closed == 3


def test_cleanup_orphan_documents_closes_stale_task_rows(monkeypatch: Any) -> None:
    """cleanup 主流程必须调用关闭陈旧任务行的步骤，且阈值不低于 2h（不误杀长任务）"""
    from app.document import tasks as tasks_pkg

    executed: list[Any] = []
    calls: list[datetime] = []

    async def _fake_close(db: Any, cutoff: datetime) -> int:
        calls.append(cutoff)
        return 2

    monkeypatch.setattr(tasks_pkg, "_close_stale_task_rows", _fake_close)
    monkeypatch.setattr(tasks_pkg, "_get_mysql_session", lambda: _FakeSession(executed))
    monkeypatch.setattr(tasks_pkg, "run_async", lambda coro: asyncio.run(coro))

    tasks_pkg.cleanup_orphan_documents()

    assert len(calls) == 1, "cleanup 必须调用 _close_stale_task_rows"
    assert utc_now_naive() - calls[0] >= timedelta(hours=1, minutes=59), "阈值不得小于 2h"


async def test_active_task_count_ignores_timed_out_rows(monkeypatch: Any) -> None:
    """进行中统计同口径：已超时未更新的行不算「进行中」，避免删除被永久拒绝"""
    from app.db.repositories.document_repository import DocumentRepository

    captured: list[Any] = []

    class _Db:
        async def scalar(self, stmt: Any) -> int:
            captured.append(stmt)
            return 0

    count = await DocumentRepository.get_active_task_count(_Db(), "doc-uuid-1")

    assert count == 0
    assert len(captured) == 1
    sql = str(captured[0]).lower()
    assert "document_task" in sql
    # 子查询的 SELECT 列表本身就含 updated_at 列名，所以只能靠「有 datetime 绑定参数」证明
    # WHERE 里加了更新时间的超时下界（该语句没有其它 datetime 参数）
    params = captured[0].compile().params
    assert any(isinstance(v, datetime) for v in params.values()), (
        "进行中统计必须按 updated_at 排除超时陈旧行"
    )
