"""P0-11 回归测试：Celery trigger 失败必须补偿（置失败态 + 明确报错），不能留 PARSING 僵尸行。

历史缺陷：upload_document 先写 MinIO + commit，再 trigger，trigger 抛错时无任何补偿，
接口还会异常上抛/静默留下 PARSING 文档与 MinIO 孤儿对象，retry 也拒绝该文档。
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from app.common.enums import (
    DocumentIndexStatusEnum,
    DocumentParseStatusEnum,
    DocumentPipelineStageEnum,
)
from app.common.exceptions import PipelineRAGBaseException
from app.manage.service import document_service

DOC_UUID = "0192f0c8-7f0a-7d3b-9f39-5a1f0d5c1e77"


class _FakeUploadFile:
    def __init__(self, filename: str = "report.txt", content: bytes = b"hello world") -> None:
        self.filename = filename
        self.content_type = "text/plain"
        self._content = content

    async def read(self, size: int = -1) -> bytes:
        return self._content


class _FakeResult:
    def __init__(self, rows: list[Any] | None = None) -> None:
        self._rows = rows or []

    def scalars(self) -> _FakeResult:
        return self

    def first(self) -> Any:
        return self._rows[0] if self._rows else None


class _FakeDb:
    def __init__(self) -> None:
        self.added: list[Any] = []
        self.commits = 0

    def add(self, obj: Any) -> None:
        self.added.append(obj)

    async def flush(self) -> None:
        return None

    async def execute(self, stmt: Any, *args: Any, **kwargs: Any) -> _FakeResult:
        return _FakeResult()

    async def commit(self) -> None:
        self.commits += 1


async def _fake_scope(_db: Any, _code: str) -> None:
    return None


async def _fake_upload(*args: Any, **kwargs: Any) -> SimpleNamespace:
    return SimpleNamespace(bucket_name="docs", object_name="docs/report.txt", object_url="http://minio/x")


async def _fake_save_log(*args: Any, **kwargs: Any) -> None:
    return None


def _patch_upload_deps(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(document_service.KnowledgeRepository, "get_scope_by_code", _fake_scope)
    monkeypatch.setattr(document_service, "upload_original_file", _fake_upload)
    monkeypatch.setattr("app.manage.service.document_async_service.save_log", _fake_save_log)


async def test_upload_marks_document_failed_when_trigger_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """trigger 失败：文档置失败态（可 retry）并抛出明确的业务异常，不留 PARSING 僵尸行"""
    _patch_upload_deps(monkeypatch)

    def _boom(doc_id: str, file_path: str) -> str:
        raise RuntimeError("broker down")

    monkeypatch.setattr(document_service, "trigger_document_pipeline", _boom)

    db = _FakeDb()
    with pytest.raises(PipelineRAGBaseException) as exc_info:
        await document_service.upload_document(db, _FakeUploadFile(), "", "报告", None)

    assert "解析任务提交失败" in str(exc_info.value)
    doc = db.added[0]
    assert doc.parse_status == DocumentParseStatusEnum.PARSE_FAILED.value
    assert doc.pipeline_stage == DocumentPipelineStageEnum.FAILED.value
    assert doc.parse_error_msg
    assert db.commits >= 2, "失败态必须显式 commit；不能只回滚"


async def test_upload_still_returns_pending_when_trigger_succeeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """成功路径行为不变：返回 pending，且失败态字段没被写入"""
    _patch_upload_deps(monkeypatch)
    monkeypatch.setattr(document_service, "trigger_document_pipeline", lambda i, p: "task-1")

    db = _FakeDb()
    result = await document_service.upload_document(db, _FakeUploadFile(), "", "报告", None)

    assert result["status"] == "pending"
    doc = db.added[0]
    assert doc.parse_status == DocumentParseStatusEnum.PARSING.value
    assert doc.pipeline_stage != DocumentPipelineStageEnum.FAILED.value


async def test_retry_marks_document_failed_when_trigger_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """retry 路径同样无补偿：trigger 失败后必须回到失败态而不是留在 PARSING"""
    doc = SimpleNamespace(
        doc_id="DOC-1",
        parse_status=DocumentParseStatusEnum.PARSE_FAILED.value,
        index_status=DocumentIndexStatusEnum.WAIT_BUILD.value,
        pipeline_stage=DocumentPipelineStageEnum.FAILED.value,
        object_name="docs/DOC-1.pdf",
        parse_error_msg="old error",
    )

    async def _get_by_doc_id(_db: Any, _doc_id: str) -> Any:
        return doc

    monkeypatch.setattr(document_service.DocumentRepository, "get_by_doc_id", _get_by_doc_id)

    def _boom(doc_id: str, file_path: str) -> str:
        raise RuntimeError("broker down")

    monkeypatch.setattr(document_service, "trigger_document_pipeline", _boom)

    db = _FakeDb()
    with pytest.raises(PipelineRAGBaseException):
        await document_service.retry_document(db, "DOC-1")

    assert doc.parse_status == DocumentParseStatusEnum.PARSE_FAILED.value
    assert doc.pipeline_stage == DocumentPipelineStageEnum.FAILED.value
    assert doc.parse_error_msg
    assert db.commits >= 1
