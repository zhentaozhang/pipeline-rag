"""B4-1 回归测试：索引构建提交失败不能把文档永久钉在 BUILDING。

历史缺陷：reindex_document 先把 index_status 写成 BUILDING，再 create_index_task
（内部 commit 任务行 + submit_pipeline）/ invalidate_cache；任一步抛错都没有回写
⇒ 文档永久停在「构建中」，而 retry_document 只接受失败态 ⇒ 用户无法自救。
"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.api import manage_document_strategy as strategy_api
from app.common.enums import (
    DocumentIndexStatusEnum,
    DocumentParseStatusEnum,
    DocumentPipelineStageEnum,
)
from app.common.exceptions import PipelineRAGFrameException
from app.common.timeutil import utc_now_naive
from app.manage.service import document_service

DOC_UUID = "0192f0c8-7f0a-7d3b-9f39-5a1f0d5c1e77"
INTERNAL_ID = 20260101


class _FakeDb:
    def __init__(self) -> None:
        self.commits = 0
        self.rollbacks = 0

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        self.rollbacks += 1


def _make_doc(**overrides: Any) -> SimpleNamespace:
    fields: dict[str, Any] = {
        "doc_id": DOC_UUID,
        "id": INTERNAL_ID,
        "object_name": "docs/report.pdf",
        "parse_status": DocumentParseStatusEnum.PARSING.value,
        "index_status": DocumentIndexStatusEnum.WAIT_BUILD.value,
        "pipeline_stage": DocumentPipelineStageEnum.PARSED.value,
        "parse_error_msg": None,
        "updated_at": utc_now_naive(),
    }
    fields.update(overrides)
    return SimpleNamespace(**fields)


def _patch_document(monkeypatch: pytest.MonkeyPatch, doc: Any) -> None:
    async def _get_by_doc_id(_db: Any, _doc_id: str) -> Any:
        return doc

    monkeypatch.setattr(document_service.DocumentRepository, "get_by_doc_id", _get_by_doc_id)


def _patch_cache(monkeypatch: pytest.MonkeyPatch, *, fail: bool = False) -> list[str]:
    import app.chat.response_cache as response_cache

    invalidated: list[str] = []

    async def _invalidate(key: str) -> None:
        invalidated.append(key)
        if fail:
            raise RuntimeError("redis down")

    monkeypatch.setattr(response_cache, "invalidate_cache", _invalidate)
    return invalidated


async def test_create_index_task_failure_writes_build_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """建任务/投递队列抛错 → 必须回写 BUILD_FAILED + error_msg，而不是留在 BUILDING"""
    doc = _make_doc()
    db = _FakeDb()
    _patch_document(monkeypatch, doc)
    _patch_cache(monkeypatch)

    async def _boom(_db: Any, _doc: Any, **_kwargs: Any) -> int:
        raise RuntimeError("broker down")

    monkeypatch.setattr(document_service, "create_index_task", _boom)

    with pytest.raises(PipelineRAGFrameException) as excinfo:
        await strategy_api.reindex_document(DOC_UUID, db, "tester")

    assert doc.index_status == DocumentIndexStatusEnum.BUILD_FAILED.value
    assert doc.index_status != DocumentIndexStatusEnum.BUILDING.value
    assert doc.parse_error_msg
    assert "broker down" in str(doc.parse_error_msg)
    assert "索引构建任务提交失败" in str(excinfo.value)
    assert db.commits >= 1
    assert db.rollbacks >= 1
    # 失败态必须可被 retry 接受，否则用户仍然无法自救
    assert document_service.is_failed_document(doc)


async def test_cache_invalidation_failure_does_not_lie_about_build_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """任务已落库并投递成功时，缓存失效失败只降级告警：不能把状态写成构建失败"""
    doc = _make_doc()
    db = _FakeDb()
    _patch_document(monkeypatch, doc)
    _patch_cache(monkeypatch, fail=True)

    async def _ok(_db: Any, _doc: Any, **_kwargs: Any) -> int:
        return 4242

    monkeypatch.setattr(document_service, "create_index_task", _ok)

    resp = await strategy_api.reindex_document(DOC_UUID, db, "tester")

    assert resp["data"]["taskId"] == "4242"
    assert doc.index_status == DocumentIndexStatusEnum.BUILDING.value
    assert document_service.is_failed_document(doc) is False


async def test_mark_index_build_failed_writes_error_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = _FakeDb()
    doc = _make_doc(index_status=DocumentIndexStatusEnum.BUILDING.value)

    await document_service.mark_index_build_failed(db, doc, RuntimeError("queue timeout"))

    assert doc.index_status == DocumentIndexStatusEnum.BUILD_FAILED.value
    assert "queue timeout" in str(doc.parse_error_msg)
    assert db.commits == 1


async def test_retry_accepts_stale_building_document(monkeypatch: pytest.MonkeyPatch) -> None:
    """BUILDING 超过 STALE_TASK_HOURS 无更新（worker 崩溃/队列丢失）必须可重试"""
    doc = _make_doc(
        index_status=DocumentIndexStatusEnum.BUILDING.value,
        updated_at=utc_now_naive() - timedelta(hours=3),
    )
    _patch_document(monkeypatch, doc)
    triggered: list[tuple[str, str]] = []
    monkeypatch.setattr(
        document_service, "trigger_document_pipeline", lambda i, p: triggered.append((i, p))
    )

    result = await document_service.retry_document(_FakeDb(), DOC_UUID)

    assert result == {"docId": DOC_UUID, "status": "retry_triggered"}
    assert triggered == [(DOC_UUID, "docs/report.pdf")]
    assert doc.index_status == DocumentIndexStatusEnum.WAIT_BUILD.value


async def test_retry_rejects_fresh_building_document(monkeypatch: pytest.MonkeyPatch) -> None:
    """刚进入 BUILDING（未超阈值）仍在正常构建窗口内，不能被重试打断"""
    doc = _make_doc(
        index_status=DocumentIndexStatusEnum.BUILDING.value,
        updated_at=utc_now_naive() - timedelta(minutes=5),
    )
    _patch_document(monkeypatch, doc)

    with pytest.raises(ValueError, match="not in a failed state"):
        await document_service.retry_document(_FakeDb(), DOC_UUID)


def test_is_stale_building_document_requires_timestamp() -> None:
    """没有 updated_at 证据时不得判定僵死（避免误判刚提交的构建）"""
    doc = _make_doc(index_status=DocumentIndexStatusEnum.BUILDING.value, updated_at=None)

    assert document_service.is_stale_building_document(doc) is False
