"""B0-3：profile 失败不得把已 INDEXED 的文档改写成"解析失败 + FAILED(-1)"。

历史缺陷：dlq._on_task_failure 对任何 document.* 任务（含 document.profile）都执行
_compensate + _update_document_failed -> parse_status=PARSE_FAILED / pipeline_stage=FAILED(-1)。
此时 ES/Neo4j/PG 数据完整、index_status 仍是 BUILD_SUCCESS，对外却呈现"解析失败"，
用户重试会全链重跑（重复向量化 + 结构节点 id 换新 + nav 索引膨胀）。
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from tests.fakes import FakeResult as _FakeResult

DOC_UUID = "0192f0c8-7f0a-7d3b-9f39-5a1f0d5c1e77"


class _AsyncNoop:
    async def __aenter__(self) -> _AsyncNoop:
        return self

    async def __aexit__(self, *exc: Any) -> bool:
        return False


class _FakeSession:
    """假 MySQL session：记录所有下发过的 SQL 文本"""

    def __init__(self, executed: list[str]) -> None:
        self._executed = executed

    async def execute(self, stmt: Any, *args: Any, **kwargs: Any) -> _FakeResult:
        self._executed.append(str(stmt))
        return _FakeResult()

    def begin(self) -> _AsyncNoop:
        return _AsyncNoop()

    async def commit(self) -> None:
        self._executed.append("COMMIT")

    async def __aenter__(self) -> _FakeSession:
        return self

    async def __aexit__(self, *exc: Any) -> bool:
        return False


@pytest.fixture
def mysql_sql(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """把 _base 的取 session 换成假 DB，捕获所有 Update 语句"""
    from app.document.tasks import _base as base

    executed: list[str] = []
    monkeypatch.setattr(base, "_get_mysql_session", lambda: _FakeSession(executed))
    return executed


def _profile_failure_total() -> float:
    from app.observability.metrics import PROFILE_FAILURE_TOTAL

    return PROFILE_FAILURE_TOTAL._value.get()


def test_profile_dead_letter_does_not_downgrade_document(
    mysql_sql: list[str],
) -> None:
    """profile 死信：不对 Document 下发任何 UPDATE，只记录明细 + 独立指标"""
    from app.document import dlq

    before = _profile_failure_total()
    dlq._on_task_failure(
        sender=SimpleNamespace(name="document.profile"),
        task_id="task-profile-1",
        exception=RuntimeError("llm down"),
        args=({"chunks": []}, DOC_UUID),
        kwargs=None,
    )

    sql = " ".join(mysql_sql).lower()
    assert mysql_sql == [], f"profile 失败不得写库，实际下发: {mysql_sql}"
    assert "parse_status" not in sql
    assert "pipeline_stage" not in sql
    assert _profile_failure_total() - before == 1


def test_parse_dead_letter_still_marks_document_failed(mysql_sql: list[str]) -> None:
    """正向对照：上游阶段（parse）死信仍然必须收敛失败态，证明捕获机制有效"""
    from app.document import dlq

    dlq._on_task_failure(
        sender=SimpleNamespace(name="document.parse"),
        task_id="task-parse-1",
        exception=RuntimeError("boom"),
        args=(DOC_UUID,),
        kwargs=None,
    )

    sql = " ".join(mysql_sql).lower()
    assert "parse_status" in sql
    assert "pipeline_stage" in sql


def test_index_dead_letter_still_marks_document_failed(mysql_sql: list[str]) -> None:
    """正向对照：index 死信（阶段可定位）仍走原有补偿 + 失败标记"""
    from app.document import dlq

    dlq._on_task_failure(
        sender=SimpleNamespace(name="document.index"),
        task_id="task-index-1",
        exception=RuntimeError("es down"),
        args=({"chunks": []}, DOC_UUID),
        kwargs=None,
    )

    sql = " ".join(mysql_sql).lower()
    assert "parse_status" in sql
    assert "pipeline_stage" in sql


def test_profile_task_module_has_no_document_downgrade_call() -> None:
    """_profile.py 自身也不得调用 _task_failed / _update_document_failed（同样的降级路径）"""
    import inspect

    from app.document.tasks import _profile

    src = inspect.getsource(_profile)
    assert "_task_failed" not in src
    assert "_update_document_failed" not in src
