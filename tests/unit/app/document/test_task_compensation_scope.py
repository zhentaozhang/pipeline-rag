"""P0-9 回归测试：补偿只清理「失败阶段自己写入的存储」，禁止删除上游产物。

历史缺陷：补偿按 failed_stage >= VECTORIZE 二分，document.index 失败的 stage 恒为
STORE_COMPLETE ⇒ 索引失败会删掉 vectorize 的 chunk/embedding 产物，重试成功后向量表为空。
"""

from __future__ import annotations

import contextlib
from types import SimpleNamespace
from typing import Any

import pytest

from app.common.enums import DocumentTaskStageEnum
from app.document.tasks import _base as base
from app.document.tasks._base import compensation_stores

DOC_UUID = "0192f0c8-7f0a-7d3b-9f39-5a1f0d5c1e77"
INTERNAL_ID = 20260101


class _FakeResult:
    def __init__(self, row: Any) -> None:
        self._row = row

    def scalar_one_or_none(self) -> Any:
        return self._row


class _AsyncNoop:
    async def __aenter__(self) -> _AsyncNoop:
        return self

    async def __aexit__(self, *exc: Any) -> bool:
        return False


class _FakeSession:
    """假 MySQL session：记录执行过的 SQL 文本"""

    def __init__(self, doc: Any, executed: list[str]) -> None:
        self._doc = doc
        self._executed = executed

    async def execute(self, stmt: Any, *args: Any, **kwargs: Any) -> _FakeResult:
        self._executed.append(str(stmt))
        return _FakeResult(self._doc)

    def begin(self) -> _AsyncNoop:
        return _AsyncNoop()

    async def __aenter__(self) -> _FakeSession:
        return self

    async def __aexit__(self, *exc: Any) -> bool:
        return False


class _FakePGConn:
    def __init__(self, executed: list[str]) -> None:
        self._executed = executed

    async def execute(self, sql: str, *args: Any) -> None:
        self._executed.append(sql)


class _FakeES:
    def __init__(self) -> None:
        self.delete_calls: list[dict[str, Any]] = []

    async def delete_by_query(self, index: str, body: dict, **kwargs: Any) -> dict:
        self.delete_calls.append({"index": index, "body": body, **kwargs})
        return {"deleted": 1}


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    doc = SimpleNamespace(id=INTERNAL_ID, doc_id=DOC_UUID)
    mysql_sql: list[str] = []
    pg_sql: list[str] = []
    es = _FakeES()

    monkeypatch.setattr(base, "_get_mysql_session", lambda: _FakeSession(doc, mysql_sql))

    @contextlib.asynccontextmanager
    async def _fake_pg_transaction():
        yield _FakePGConn(pg_sql)

    monkeypatch.setattr("app.infra.pg.transaction", _fake_pg_transaction)
    monkeypatch.setattr("app.infra.es.get_es", lambda: es)
    monkeypatch.setattr(
        "app.config.get_settings",
        lambda: SimpleNamespace(neo4j=SimpleNamespace(enabled=False)),
    )
    return SimpleNamespace(mysql_sql=mysql_sql, pg_sql=pg_sql, es=es)


def test_compensation_store_mapping_is_stage_exact() -> None:
    """补偿映射按阶段精确声明，而不是 >= 比较"""
    assert compensation_stores(DocumentTaskStageEnum.STORE_COMPLETE.value) == frozenset(
        {"es_chunk", "neo4j"}
    )
    assert compensation_stores(DocumentTaskStageEnum.VECTORIZE.value) == frozenset(
        {"mysql_chunks", "pg_embedding", "pg_chunk"}
    )
    assert compensation_stores(DocumentTaskStageEnum.CHUNK_EXECUTE.value) == frozenset(
        {"mysql_parent_blocks"}
    )
    assert compensation_stores(DocumentTaskStageEnum.CONTENT_PARSE.value) == frozenset()
    # 未知阶段/未识别任务一律不删任何存储
    assert compensation_stores(DocumentTaskStageEnum.CHUNK_POST_PROCESS.value) == frozenset()
    assert compensation_stores(None) == frozenset()


async def test_index_stage_compensation_keeps_vectorize_artifacts(env: SimpleNamespace) -> None:
    """document.index 失败只清 ES/Neo4j，绝不动 chunk / 父块 / 向量"""
    await base._compensate_async(DOC_UUID, DocumentTaskStageEnum.STORE_COMPLETE.value)

    mysql_sql = " ".join(env.mysql_sql).lower()
    assert "document_chunk" not in mysql_sql
    assert "document_parent_block" not in mysql_sql
    assert "pipeline_rag_document_embedding" not in mysql_sql
    # 不许出现回退 pipeline_stage 的 UPDATE（SELECT 里出现列名是正常的）
    updates = [s for s in env.mysql_sql if s.lstrip().upper().startswith("UPDATE")]
    assert not any("pipeline_stage" in s.lower() for s in updates), "补偿不得回退 pipeline_stage"
    assert env.pg_sql == []
    assert len(env.es.delete_calls) == 1
    assert env.es.delete_calls[0]["body"]["query"]["term"]["documentId"] == INTERNAL_ID


async def test_vectorize_stage_compensation_clears_only_vectorize_artifacts(
    env: SimpleNamespace,
) -> None:
    """vectorize 失败清自己的 chunk/向量，但不碰 chunk 阶段写入的父块，也不动 ES"""
    await base._compensate_async(DOC_UUID, DocumentTaskStageEnum.VECTORIZE.value)

    mysql_sql = " ".join(env.mysql_sql).lower()
    assert "pipeline_rag_document_chunk" in mysql_sql
    assert "document_parent_block" not in mysql_sql
    assert any("pipeline_rag_document_embedding" in sql for sql in env.pg_sql)
    assert any("document_chunk" in sql for sql in env.pg_sql)
    assert env.es.delete_calls == []


async def test_parse_stage_compensation_touches_nothing(env: SimpleNamespace) -> None:
    """parse 阶段（含 chunk 阶段）的 MySQL 写入在事务内原子，补偿既不删数据也不回退 stage"""
    await base._compensate_async(DOC_UUID, DocumentTaskStageEnum.CONTENT_PARSE.value)

    assert env.mysql_sql == []
    assert env.pg_sql == []
    assert env.es.delete_calls == []


class _FakeTaskSelf:
    def __init__(self) -> None:
        self.request = SimpleNamespace(id="task-1")
        self.retried: list[Exception] = []

    def retry(self, *, exc: Exception) -> None:
        self.retried.append(exc)


def test_task_failed_survives_compensation_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """补偿自身抛错也必须被吞掉，不能掩盖原始失败、也不能吞掉 retry"""
    called: list[str] = []
    monkeypatch.setattr(base, "_save_log", lambda *a, **k: called.append("save_log"))
    monkeypatch.setattr(base, "_update_task_status", lambda *a, **k: called.append("task_status"))
    monkeypatch.setattr(base, "_update_document_failed", lambda *a, **k: called.append("doc_failed"))

    def _boom(doc_id: str, stage: int) -> None:
        raise RuntimeError("compensation exploded")

    monkeypatch.setattr(base, "_compensate", _boom)

    task_self = _FakeTaskSelf()
    original = RuntimeError("index write failed")
    base._task_failed(task_self, DOC_UUID, DocumentTaskStageEnum.STORE_COMPLETE.value, "索引失败", original)

    assert task_self.retried == [original]
    assert "task_status" in called
