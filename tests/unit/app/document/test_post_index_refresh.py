"""索引完成后的缓存失效与路由同步（app/document/tasks/_index.py）。

两个副作用都必须执行，且任一失败都不能反过来让索引任务失败——
否则"索引成功但检索看不到新内容"会变成"索引失败"这样一个更难排查的现象。
"""

from contextlib import asynccontextmanager

import pytest

import app.document.tasks._index as index_module
from app.document.tasks._index import _refresh_after_index


def _patch_db(monkeypatch, internal_id):
    class _Result:
        def scalar_one_or_none(self):
            return internal_id

    class _DB:
        async def execute(self, stmt):
            return _Result()

    @asynccontextmanager
    async def _session():
        yield _DB()

    monkeypatch.setattr(index_module, "_get_mysql_session", _session)
    return _DB


@pytest.mark.asyncio
async def test_invalidates_cache_with_internal_id(monkeypatch):
    _patch_db(monkeypatch, 42)
    seen = {}

    async def fake_invalidate(doc_id):
        seen["doc_id"] = doc_id
        return 1

    async def fake_sync():
        seen["synced"] = True

    monkeypatch.setattr("app.chat.response_cache.invalidate_cache", fake_invalidate)
    monkeypatch.setattr("app.infra.route_indexer.sync_all_routes", fake_sync)

    await _refresh_after_index("doc-uuid")

    assert seen["doc_id"] == "42"
    assert seen["synced"] is True


@pytest.mark.asyncio
async def test_missing_document_falls_back_to_full_invalidate(monkeypatch):
    _patch_db(monkeypatch, None)
    seen = {}

    async def fake_invalidate(doc_id):
        seen["doc_id"] = doc_id
        return 1

    async def fake_sync():
        seen["synced"] = True

    monkeypatch.setattr("app.chat.response_cache.invalidate_cache", fake_invalidate)
    monkeypatch.setattr("app.infra.route_indexer.sync_all_routes", fake_sync)

    await _refresh_after_index("doc-uuid")

    assert seen["doc_id"] is None
    assert seen["synced"] is True


@pytest.mark.asyncio
async def test_cache_failure_does_not_block_route_sync(monkeypatch):
    _patch_db(monkeypatch, 42)
    seen = {"synced": False}

    async def boom(doc_id):
        raise RuntimeError("redis down")

    async def fake_sync():
        seen["synced"] = True

    monkeypatch.setattr("app.chat.response_cache.invalidate_cache", boom)
    monkeypatch.setattr("app.infra.route_indexer.sync_all_routes", fake_sync)

    await _refresh_after_index("doc-uuid")

    assert seen["synced"] is True


@pytest.mark.asyncio
async def test_route_sync_failure_is_swallowed(monkeypatch):
    _patch_db(monkeypatch, 42)

    async def fake_invalidate(doc_id):
        return 1

    async def boom():
        raise RuntimeError("es down")

    monkeypatch.setattr("app.chat.response_cache.invalidate_cache", fake_invalidate)
    monkeypatch.setattr("app.infra.route_indexer.sync_all_routes", boom)

    # 不应抛出：路由同步失败不能反过来把索引任务判失败
    await _refresh_after_index("doc-uuid")
