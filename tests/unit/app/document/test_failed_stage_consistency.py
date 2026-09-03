"""P0-10 回归测试：失败态与 pipeline_stage 解耦，cleanup / retry 口径一致。

历史缺陷：parse 失败只把 stage 回退到 INIT(0)，cleanup 只扫 PARSED..VECTORIZED
⇒ 文档永久停在"解析中"；retry 又要求 PARSE_FAILED ⇒ 死锁。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.dialects import mysql

from app.common.enums import (
    DocumentIndexStatusEnum,
    DocumentParseStatusEnum,
    DocumentPipelineStageEnum,
    DocumentTaskStageEnum,
)
from app.document.tasks import _base as base
from app.document.tasks import _stale_orphan_stmt
from app.manage.service import document_service
from app.manage.service.document_service import is_failed_document

DOC_UUID = "0192f0c8-7f0a-7d3b-9f39-5a1f0d5c1e77"


class _FakeTaskSelf:
    def __init__(self) -> None:
        self.request = SimpleNamespace(id="task-parse-fail")
        self.retried: list[Exception] = []

    def retry(self, *, exc: Exception) -> None:
        self.retried.append(exc)


class _FakeDb:
    def __init__(self) -> None:
        self.commits = 0

    async def commit(self) -> None:
        self.commits += 1


def test_task_failed_marks_document_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    """任务失败必须落 PARSE_FAILED + FAILED，而不是只回退 stage"""
    recorded: list[tuple[str, str]] = []
    monkeypatch.setattr(base, "_save_log", lambda *a, **k: None)
    monkeypatch.setattr(base, "_compensate", lambda *a, **k: None)
    monkeypatch.setattr(base, "_update_task_status", lambda *a, **k: None)
    monkeypatch.setattr(base, "_update_document_failed", lambda doc_id, msg: recorded.append((doc_id, msg)))

    task_self = _FakeTaskSelf()
    exc = RuntimeError("pdf parse crashed")
    base._task_failed(task_self, DOC_UUID, DocumentTaskStageEnum.CONTENT_PARSE.value, "解析失败", exc)

    assert len(recorded) == 1
    doc_id, msg = recorded[0]
    assert doc_id == DOC_UUID
    assert "解析失败" in msg and "pdf parse crashed" in msg
    assert task_self.retried == [exc]


def test_cleanup_query_includes_parse_failed_zombies() -> None:
    """cleanup 必须能扫到「已失败但 stage 未收敛」的僵尸行，同时保留原中间态扫描"""
    stmt = _stale_orphan_stmt(datetime.now() - timedelta(hours=2))
    sql = " ".join(str(stmt.compile(dialect=mysql.dialect(), compile_kwargs={"literal_binds": True})).split())
    sql_low = sql.lower()

    assert f"parse_status = {DocumentParseStatusEnum.PARSE_FAILED.value}" in sql_low
    assert f"pipeline_stage != {DocumentPipelineStageEnum.FAILED.value}" in sql_low
    assert (
        f"pipeline_stage between {DocumentPipelineStageEnum.PARSED.value} "
        f"and {DocumentPipelineStageEnum.VECTORIZED.value}" in sql_low
    )
    assert "order by" in sql_low and "limit" in sql_low


def test_is_failed_document_decoupled_from_stage() -> None:
    """失败态以状态字段为准：stage 被写成 FAILED 也算失败态，可被 retry 接受"""
    assert is_failed_document(
        SimpleNamespace(
            parse_status=DocumentParseStatusEnum.PARSE_FAILED.value,
            index_status=DocumentIndexStatusEnum.WAIT_BUILD.value,
            pipeline_stage=DocumentPipelineStageEnum.INIT.value,
        )
    )
    assert is_failed_document(
        SimpleNamespace(
            parse_status=DocumentParseStatusEnum.PARSING.value,
            index_status=DocumentIndexStatusEnum.WAIT_BUILD.value,
            pipeline_stage=DocumentPipelineStageEnum.FAILED.value,
        )
    )
    assert is_failed_document(
        SimpleNamespace(
            parse_status=DocumentParseStatusEnum.PARSING.value,
            index_status=DocumentIndexStatusEnum.BUILD_FAILED.value,
            pipeline_stage=DocumentPipelineStageEnum.CHUNKED.value,
        )
    )
    assert not is_failed_document(
        SimpleNamespace(
            parse_status=DocumentParseStatusEnum.PARSING.value,
            index_status=DocumentIndexStatusEnum.WAIT_BUILD.value,
            pipeline_stage=DocumentPipelineStageEnum.PARSED.value,
        )
    )


async def test_retry_document_accepts_failed_stage(monkeypatch: pytest.MonkeyPatch) -> None:
    """retry 与 cleanup 同口径：stage=FAILED 的失败文档可重试，并重置 stage"""
    doc = SimpleNamespace(
        doc_id="DOC-1",
        parse_status=DocumentParseStatusEnum.PARSING.value,
        index_status=DocumentIndexStatusEnum.WAIT_BUILD.value,
        pipeline_stage=DocumentPipelineStageEnum.FAILED.value,
        object_name="docs/DOC-1.pdf",
        parse_error_msg="boom",
    )

    async def _get_by_doc_id(_db: Any, _doc_id: str) -> Any:
        return doc

    triggered: list[tuple[str, str]] = []
    monkeypatch.setattr(document_service.DocumentRepository, "get_by_doc_id", _get_by_doc_id)
    monkeypatch.setattr(
        document_service, "trigger_document_pipeline", lambda i, p: triggered.append((i, p))
    )

    db = _FakeDb()
    result = await document_service.retry_document(db, "DOC-1")

    assert result == {"docId": "DOC-1", "status": "retry_triggered"}
    assert triggered == [("DOC-1", "docs/DOC-1.pdf")]
    assert doc.parse_status == DocumentParseStatusEnum.PARSING.value
    assert doc.pipeline_stage == DocumentPipelineStageEnum.INIT.value
    assert doc.parse_error_msg is None
