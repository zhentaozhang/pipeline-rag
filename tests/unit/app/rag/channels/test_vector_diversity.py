"""向量通道的候选配额与查询归一化（app/rag/channels/vector.py）。

配额解决的是"top-k 被同一父块的近似重复子块占满"：父块提升只合并、不补位，
所以必须在这里腾出位置。
"""

import types

import pytest

import app.rag.channels.vector as vector_module
from app.contracts import SubQuestion
from app.rag.channels.vector import VectorRetrievalChannel


def _sub(text="如何配置数据库"):
    return SubQuestion(index=0, text=text, tenant_id="t1")


class _Provider:
    def __init__(self, seen):
        self.seen = seen

    async def embed_batch(self, texts):
        self.seen.extend(texts)
        return [[0.1, 0.2, 0.3]]


@pytest.fixture
def make_channel(monkeypatch):
    def _make(**rag_overrides):
        seen: list[str] = []
        monkeypatch.setattr(vector_module, "get_embedding_provider", lambda: _Provider(seen))
        rag = types.SimpleNamespace(
            vector_top_k=rag_overrides.pop("vector_top_k", 10), **rag_overrides
        )
        monkeypatch.setattr(
            vector_module,
            "settings",
            types.SimpleNamespace(
                llm=types.SimpleNamespace(embedding_model="emb-model"),
                rag=rag,
            ),
        )
        return VectorRetrievalChannel(), seen

    return _make


def _row(chunk_id, similarity, parent_id=1, document_id=1):
    return {
        "chunk_id": chunk_id,
        "content": f"内容{chunk_id}",
        "section_path": "第一章",
        "document_id": document_id,
        "parent_block_id": parent_id,
        "document_name": "手册",
        "similarity": similarity,
    }


class TestOverfetch:
    @pytest.mark.asyncio
    async def test_always_overfetches_for_diversity(self, make_channel, monkeypatch):
        channel, _ = make_channel(vector_top_k=3)
        captured = {}

        async def fake_fetch(sql, *args):
            captured["limit"] = args[-1]
            return []

        monkeypatch.setattr("app.infra.pg.fetch", fake_fetch)
        await channel.retrieve(_sub())
        assert captured["limit"] == 6


class TestDiversityQuota:
    @pytest.mark.asyncio
    async def test_caps_three_per_parent_and_keeps_order(self, make_channel, monkeypatch):
        channel, _ = make_channel(vector_top_k=10)

        rows = [
            _row("a", 0.9, parent_id=1),
            _row("b", 0.8, parent_id=1),
            _row("c", 0.7, parent_id=1),
            _row("d", 0.6, parent_id=1),
            _row("e", 0.5, parent_id=2),
        ]

        async def fake_fetch(sql, *args):
            return rows

        monkeypatch.setattr("app.infra.pg.fetch", fake_fetch)
        results = await channel.retrieve(_sub())
        assert [e.chunk_id for e in results] == ["a", "b", "c", "e"]

    @pytest.mark.asyncio
    async def test_quota_never_exceeds_limit(self, make_channel, monkeypatch):
        channel, _ = make_channel(vector_top_k=2)

        rows = [_row(str(i), 1.0 - i / 100, parent_id=i) for i in range(6)]

        async def fake_fetch(sql, *args):
            return rows

        monkeypatch.setattr("app.infra.pg.fetch", fake_fetch)
        results = await channel.retrieve(_sub())
        assert len(results) == 2


class TestCanonicalQuery:
    @pytest.mark.asyncio
    async def test_uses_canonical_text(self, make_channel, monkeypatch):
        channel, seen = make_channel()

        async def fake_fetch(sql, *args):
            return []

        monkeypatch.setattr("app.infra.pg.fetch", fake_fetch)
        await channel.retrieve(_sub("请问第八条怎么规定"))
        assert seen == ["第8条怎么规定"]

    @pytest.mark.asyncio
    async def test_parent_quota_caps_parent_rows(self, make_channel, monkeypatch):
        channel, _ = make_channel(vector_top_k=6)

        rows = [
            _row("p1", 0.99, parent_id=1),
            _row("p2", 0.98, parent_id=2),
            _row("p3", 0.97, parent_id=3),
            _row("c1", 0.90, parent_id=10),
            _row("c2", 0.89, parent_id=11),
            _row("c3", 0.88, parent_id=12),
        ]
        for row, role in zip(
            rows, ["parent", "parent", "parent", "child", "child", "child"], strict=True
        ):
            row["chunk_role"] = role

        captured = {}

        async def fake_fetch(sql, *args):
            captured["sql"] = sql
            return rows

        monkeypatch.setattr("app.infra.pg.fetch", fake_fetch)
        results = await channel.retrieve(_sub())

        # 概念型：SQL 不再限 child；父块最多占 limit//3 = 2 条，其余位置留给 child
        assert "chunk_role = 'child'" not in captured["sql"]
        assert [e.chunk_id for e in results] == ["p1", "p2", "c1", "c2", "c3"]
