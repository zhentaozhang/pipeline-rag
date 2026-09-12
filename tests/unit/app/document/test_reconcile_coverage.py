"""B4-6 回归测试：对账补 chunk 条数 / 反向差集 / MinIO 残留，且只报告不删除。"""

from __future__ import annotations

import contextlib
from types import SimpleNamespace
from typing import Any

import pytest

from app.document.tasks import reconcile as rec

DOC_A = 1
DOC_B = 2


@contextlib.asynccontextmanager
async def _noop_breaker():
    yield


class _NoDeleteFakeES:
    """ES 替身：返回 terms agg 分桶；任何删除调用都判失败"""

    def __init__(self, buckets: list[dict]) -> None:
        self.buckets = buckets
        self.search_calls: list[dict[str, Any]] = []
        self.write_calls: list[str] = []

    async def search(self, index: str, body: dict) -> dict:
        self.search_calls.append({"index": index, "body": body})
        return {"aggregations": {"docs": {"buckets": self.buckets}}}

    async def delete_by_query(self, *_args: Any, **_kwargs: Any) -> dict:
        self.write_calls.append("delete_by_query")
        raise AssertionError("对账报告不得自动删除")

    async def delete(self, *_args: Any, **_kwargs: Any) -> dict:
        self.write_calls.append("delete")
        raise AssertionError("对账报告不得自动删除")


class _NoDeleteFakeMinio:
    def __init__(self, objects: list[str]) -> None:
        self._objects = objects
        self.list_calls: list[dict[str, Any]] = []

    def list_objects(self, bucket: str, prefix: str = "", recursive: bool = False) -> list:
        self.list_calls.append({"bucket": bucket, "prefix": prefix, "recursive": recursive})
        return [
            SimpleNamespace(object_name=name) for name in self._objects if name.startswith(prefix)
        ]

    def remove_object(self, *_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("对账报告不得自动删除 MinIO 对象")

    def remove_objects(self, *_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("对账报告不得自动删除 MinIO 对象")


def _patch_es(monkeypatch: pytest.MonkeyPatch, fake: _NoDeleteFakeES) -> _NoDeleteFakeES:
    import app.infra.es as es_module

    monkeypatch.setattr(es_module, "get_es", lambda: fake)
    monkeypatch.setattr(es_module, "get_es_breaker", lambda: _noop_breaker())
    return fake


# ---------------------------------------------------------------- 纯函数差集


def test_chunk_count_gaps_reports_mysql_chunks_missing_in_es() -> None:
    """DB 5 条 / ES 3 条 ⇒ 报告 2 条缺失"""
    gaps = rec._compute_chunk_count_gaps({DOC_A: 5}, {DOC_A: 3})

    assert gaps["missing_in_es"] == {DOC_A: 2}
    assert sum(gaps["missing_in_es"].values()) == 2
    assert gaps["missing_in_mysql"] == {}


def test_chunk_count_gaps_reports_es_docs_missing_in_mysql() -> None:
    """反向差集：ES 有、MySQL 无记录/条数不足"""
    gaps = rec._compute_chunk_count_gaps({}, {DOC_B: 1})

    assert gaps["missing_in_mysql"] == {DOC_B: 1}
    assert gaps["missing_in_es"] == {}


def test_chunk_count_gaps_empty_when_consistent() -> None:
    gaps = rec._compute_chunk_count_gaps({DOC_A: 5}, {DOC_A: 5})

    assert gaps == {"missing_in_es": {}, "missing_in_mysql": {}}


def test_minio_residuals_are_objects_without_db_reference() -> None:
    residuals = rec._compute_minio_residuals({"docs/a.pdf", "docs/orphan.bin"}, {"docs/a.pdf"})

    assert residuals == ["docs/orphan.bin"]


# ---------------------------------------------------------------- 只读对账


async def test_reconcile_chunk_counts_reports_gap_without_deleting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_es = _patch_es(monkeypatch, _NoDeleteFakeES([{"key": DOC_A, "doc_count": 3}]))

    async def _mysql_counts() -> dict[int, int]:
        return {DOC_A: 5}

    monkeypatch.setattr(rec, "_mysql_chunk_counts", _mysql_counts)

    report = await rec._reconcile_chunk_counts({DOC_A})

    assert report["mysql_chunks"] == 5
    assert report["es_chunks"] == 3
    assert report["missing_in_es"] == {DOC_A: 2}
    assert report["missing_in_es_total"] == 2
    assert report["removed"] == 0
    assert fake_es.write_calls == []


async def test_es_document_counts_uses_doc_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_es = _patch_es(
        monkeypatch,
        _NoDeleteFakeES(
            [{"key": DOC_A, "doc_count": 3}, {"key": DOC_B, "doc_count": 1}, {"key": "bad"}]
        ),
    )

    counts = await rec._es_document_counts("any-index")

    assert counts == {DOC_A: 3, DOC_B: 1}
    assert fake_es.write_calls == []


async def test_reconcile_minio_residuals_reports_without_deleting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.infra.minio as minio_module

    fake_minio = _NoDeleteFakeMinio(["docs/a.pdf", "docs/orphan.bin"])
    monkeypatch.setattr(minio_module, "get_minio", lambda: fake_minio)

    async def _known() -> set[str]:
        return {"docs/a.pdf"}

    monkeypatch.setattr(rec, "_mysql_referenced_objects", _known)

    report = await rec._reconcile_minio_residuals()

    assert report["stored"] == 2
    assert report["residuals"] == 1
    assert report["sample"] == ["docs/orphan.bin"]
    assert report["removed"] == 0
    assert len(fake_minio.list_calls) == 1


async def test_reconcile_minio_residuals_degrades_on_storage_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.infra.minio as minio_module

    def _boom() -> Any:
        raise RuntimeError("MinIO not initialized")

    monkeypatch.setattr(minio_module, "get_minio", _boom)

    report = await rec._reconcile_minio_residuals()

    assert report["residuals"] == 0
    assert report["removed"] == 0
    assert "MinIO not initialized" in str(report.get("error", ""))
