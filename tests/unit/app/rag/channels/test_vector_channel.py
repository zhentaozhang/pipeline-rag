import types

import pytest

import app.rag.channels.vector as vector_module
from app.common.lru import LRUCache
from app.contracts import SubQuestion
from app.rag.channels.vector import VectorRetrievalChannel


def make_sub_question(**overrides):
    defaults = dict(index=0, text="如何配置数据库", tenant_id="")
    defaults.update(overrides)
    return SubQuestion(**defaults)


class FakeProvider:
    """把 FakeEmbeddingClient 包成 EmbeddingProvider。

    向量通道只认 embed_batch；包一层是为了继续用同一个 client 记录调用参数。
    """

    def __init__(self, client):
        self.client = client
        self.batches = []

    async def embed_batch(self, texts):
        self.batches.append(list(texts))
        out = []
        for t in texts:
            model = vector_module.settings.llm.embedding_model
            resp = await self.client._create(model=model, input=t)
            out.append(resp.data[0].embedding)
        return out


class FakeEmbeddingClient:
    def __init__(self, embedding=None, error=None):
        self.embedding = embedding if embedding is not None else [0.1, 0.2, 0.3]
        self.error = error
        self.calls = []
        self.embeddings = types.SimpleNamespace(create=self._create)

    async def _create(self, model=None, input=None):
        self.calls.append((model, input))
        if self.error:
            raise self.error
        return types.SimpleNamespace(data=[types.SimpleNamespace(embedding=self.embedding)])


@pytest.fixture
def make_channel(monkeypatch):
    def _make(embedding=None, error=None, vector_top_k=20):
        client = FakeEmbeddingClient(embedding=embedding, error=error)
        monkeypatch.setattr(
            vector_module,
            "get_embedding_provider",
            lambda: FakeProvider(client),
        )
        monkeypatch.setattr(
            vector_module,
            "settings",
            types.SimpleNamespace(
                llm=types.SimpleNamespace(embedding_model="emb-model"),
                rag=types.SimpleNamespace(vector_top_k=vector_top_k),
            ),
        )
        channel = VectorRetrievalChannel()
        return channel, client

    return _make


class TestFormatEmbedding:
    """float32 精度序列化：str(float) 会打出 float32 无法表达的尾数，改用 .7g。"""

    def test_short_values_stay_short(self):
        from app.rag.channels.vector import _format_embedding

        assert _format_embedding([0.1, 0.2, 0.3]) == "[0.1,0.2,0.3]"

    def test_scientific_notation(self):
        from app.rag.channels.vector import _format_embedding

        assert _format_embedding([1e-7, -1e-9]) == "[1e-07,-1e-09]"

    def test_float32_precision_truncated(self):
        from app.rag.channels.vector import _format_embedding

        s = _format_embedding([0.3333333333333333])
        assert s == "[0.3333333]"

    def test_int_coerced_to_float(self):
        from app.rag.channels.vector import _format_embedding

        assert _format_embedding([1, 2]) == "[1,2]"


class TestBuildSql:
    def test_embedding_first_param(self):
        sql, args = VectorRetrievalChannel._build_sql(
            make_sub_question(tenant_id="t1"), "[1,2]", 10
        )
        assert args[0] == "[1,2]"
        assert "1 - (embedding <=> $1::vector) AS similarity" in sql
        assert "ORDER BY embedding <=> $1::vector ASC LIMIT $3" in sql

    def test_empty_tenant_falls_back_to_default(self):
        """tenant_id 缺失时必须 fail-closed 到 default，而不是跨租户全表检索。"""
        sql, args = VectorRetrievalChannel._build_sql(make_sub_question(tenant_id=""), "[1]", 10)
        assert "AND tenant_id = $2" in sql
        assert args[1] == "default"

    def test_blank_tenant_falls_back_to_default(self):
        sql, args = VectorRetrievalChannel._build_sql(make_sub_question(tenant_id="   "), "[1]", 10)
        assert args[1] == "default"

    def test_tenant_and_scope(self):
        sub = make_sub_question(tenant_id="t1", scope_code="s1")
        sql, args = VectorRetrievalChannel._build_sql(sub, "[1]", 10)
        assert "tenant_id = $2" in sql
        assert "scope_code' = $3" in sql
        assert args[1:3] == ["t1", "s1"]

    def test_doc_ids_any(self):
        sub = make_sub_question(tenant_id="t1", doc_ids=["5", "x", "0"])
        sql, args = VectorRetrievalChannel._build_sql(sub, "[1]", 10)
        assert "tenant_id = $2" in sql
        assert "document_id = ANY($3::bigint[])" in sql
        assert args[2] == [5]

    def test_structure_section_canonical_item(self):
        sub = make_sub_question(
            tenant_id="t1",
            structure_node_id=9,
            section_path="第一章",
            canonical_path="/document",
            item_index=2,
        )
        sql, args = VectorRetrievalChannel._build_sql(sub, "[1]", 10)
        assert "structure_node_id = $3" in sql
        assert args[2] == 9
        assert "section_path LIKE $4" in sql
        assert args[3] == "第一章%"
        assert "canonical_path LIKE $5" in sql
        assert "item_index = $6" in sql

    def test_document_name_ilike_any(self):
        sub = make_sub_question(tenant_id="t1", document_name_hints=["部署", "配置"])
        sql, args = VectorRetrievalChannel._build_sql(sub, "[1]", 10)
        assert "documentName' ILIKE ANY(ARRAY[$3, $4])" in sql
        assert args[2:4] == ["%部署%", "%配置%"]

    def test_business_category_any(self):
        sub = make_sub_question(tenant_id="t1", business_category_hints=["A", "B"])
        sql, args = VectorRetrievalChannel._build_sql(sub, "[1]", 10)
        assert "businessCategory' = ANY(ARRAY[$3, $4])" in sql
        assert args[2:4] == ["A", "B"]

    def test_document_tag_overlap(self):
        sub = make_sub_question(tenant_id="t1", document_tag_hints=["x", "y"])
        sql, args = VectorRetrievalChannel._build_sql(sub, "[1]", 10)
        assert "&& ARRAY[$3, $4]" in sql
        assert args[2:4] == ["x", "y"]

    def test_limit_param(self):
        sub = make_sub_question(tenant_id="t1", document_name_hints=["手册"])
        sql, args = VectorRetrievalChannel._build_sql(sub, "[1]", 25)
        assert "tenant_id = $2" in sql
        assert "ILIKE ANY(ARRAY[$3])" in sql
        assert "LIMIT $4" in sql
        assert args[-1] == 25

    def test_default_include_deprecated_none_filters_active(self):
        """include_deprecated=None（默认）时只看现行有效文档，与 False 等价。"""
        sql, args = VectorRetrievalChannel._build_sql(make_sub_question(tenant_id="t1"), "[1]", 10)
        assert "COALESCE(metadata_json->>'status', 'active') = 'active'" in sql

    def test_include_deprecated_false_filters_active(self):
        sql, _ = VectorRetrievalChannel._build_sql(
            make_sub_question(tenant_id="t1", include_deprecated=False), "[1]", 10
        )
        assert "COALESCE(metadata_json->>'status', 'active') = 'active'" in sql

    def test_include_deprecated_true_skips_active_filter(self):
        """include_deprecated=True 时放行作废文档，不附加 active 过滤。"""
        sql, _ = VectorRetrievalChannel._build_sql(
            make_sub_question(tenant_id="t1", include_deprecated=True), "[1]", 10
        )
        assert "COALESCE(metadata_json->>'status'" not in sql

    def test_status_filter_wins_over_deprecated_flag(self):
        """status_filter 显式指定时优先于 include_deprecated 判定。"""
        sql, args = VectorRetrievalChannel._build_sql(
            make_sub_question(tenant_id="t1", status_filter="deprecated", include_deprecated=False),
            "[1]",
            10,
        )
        assert "metadata_json->>'status' = $3" in sql
        assert args[2] == "deprecated"
        assert "COALESCE(metadata_json->>'status'" not in sql


class TestEmbed:
    @pytest.mark.asyncio
    async def test_embed_calls_api(self, make_channel):
        channel, client = make_channel()
        embedding = await channel._embed("查询文本")
        assert embedding == [0.1, 0.2, 0.3]
        assert client.calls[0][0] == "emb-model"
        assert client.calls[0][1] == "查询文本"

    @pytest.mark.asyncio
    async def test_embed_error(self, make_channel):
        channel, _ = make_channel(error=RuntimeError("no key"))
        with pytest.raises(RuntimeError):
            await channel._embed("q")


class TestEvidenceMetadata:
    """证据元数据契约：SQL 已取到的 document_name / section_path 必须落到 Evidence。

    缺失时下游 PromptAssembly 只能渲染"章节：未识别"，引用溯源不可核对。
    """

    @pytest.mark.asyncio
    async def test_maps_document_name_and_section_path(self, make_channel, monkeypatch):
        channel, _ = make_channel()

        async def fake_fetch(sql, *args):
            return [
                {
                    "chunk_id": 7,
                    "content": "试用期不得超过六个月",
                    "section_path": "1. 总则 > 1.2 试用期",
                    "document_id": 5,
                    "document_name": "员工手册",
                    "similarity": 0.8,
                }
            ]

        monkeypatch.setattr("app.infra.pg.fetch", fake_fetch)
        results = await channel.retrieve(make_sub_question())
        ev = results[0]
        assert ev.document_name == "员工手册"
        assert ev.section_path == "1. 总则 > 1.2 试用期"
        assert ev.section_title == "1.2 试用期"

    @pytest.mark.asyncio
    async def test_section_title_from_single_segment(self, make_channel, monkeypatch):
        channel, _ = make_channel()

        async def fake_fetch(sql, *args):
            return [
                {
                    "chunk_id": 8,
                    "content": "正文",
                    "section_path": "试用期",
                    "document_id": 5,
                    "document_name": "员工手册",
                    "similarity": 0.7,
                }
            ]

        monkeypatch.setattr("app.infra.pg.fetch", fake_fetch)
        results = await channel.retrieve(make_sub_question())
        assert results[0].section_title == "试用期"

    @pytest.mark.asyncio
    async def test_empty_metadata_stays_empty(self, make_channel, monkeypatch):
        channel, _ = make_channel()

        async def fake_fetch(sql, *args):
            return [
                {
                    "chunk_id": 9,
                    "content": "正文",
                    "section_path": None,
                    "document_id": 5,
                    "document_name": None,
                    "similarity": 0.6,
                }
            ]

        monkeypatch.setattr("app.infra.pg.fetch", fake_fetch)
        results = await channel.retrieve(make_sub_question())
        ev = results[0]
        assert ev.document_name == ""
        assert ev.section_path == ""
        assert ev.section_title is None


class TestRetrieve:
    @pytest.mark.asyncio
    async def test_success_mapping(self, make_channel, monkeypatch):
        channel, client = make_channel()

        captured = {}

        async def fake_fetch(sql, *args):
            captured["sql"] = sql
            captured["args"] = args
            return [
                {
                    "chunk_id": 1,
                    "content": "正文",
                    "section_path": "第一章",
                    "document_id": 5,
                    "document_name": "手册",
                    "similarity": 0.9,
                }
            ]

        monkeypatch.setattr("app.infra.pg.fetch", fake_fetch)
        results = await channel.retrieve(make_sub_question())
        assert len(results) == 1
        assert results[0].chunk_id == "1"
        assert results[0].content == "正文"
        assert results[0].title == "第一章"
        assert results[0].score == 0.9
        assert results[0].channel == "vector"
        assert results[0].doc_id == "5"
        assert captured["args"][0] == "[0.1,0.2,0.3]"

    @pytest.mark.asyncio
    async def test_title_falls_back_to_document_name(self, make_channel, monkeypatch):
        channel, _ = make_channel()

        async def fake_fetch(sql, *args):
            return [
                {
                    "chunk_id": 1,
                    "content": "正文",
                    "section_path": "",
                    "document_id": 5,
                    "document_name": "部署手册",
                    "similarity": 0.5,
                }
            ]

        monkeypatch.setattr("app.infra.pg.fetch", fake_fetch)
        results = await channel.retrieve(make_sub_question())
        assert results[0].title == "部署手册"

    @pytest.mark.asyncio
    async def test_title_unknown_fallback(self, make_channel, monkeypatch):
        channel, _ = make_channel()

        async def fake_fetch(sql, *args):
            return [
                {
                    "chunk_id": 1,
                    "content": "正文",
                    "section_path": "",
                    "document_id": 5,
                    "document_name": "",
                    "similarity": 0.5,
                }
            ]

        monkeypatch.setattr("app.infra.pg.fetch", fake_fetch)
        results = await channel.retrieve(make_sub_question())
        assert results[0].title == "未知文档片段"

    @pytest.mark.asyncio
    async def test_embed_failure_returns_empty(self, make_channel):
        channel, _ = make_channel(error=RuntimeError("embed down"))
        assert await channel.retrieve(make_sub_question()) == []

    @pytest.mark.asyncio
    async def test_pg_failure_returns_empty(self, make_channel, monkeypatch):
        channel, _ = make_channel()

        async def fake_fetch(sql, *args):
            raise RuntimeError("pg down")

        monkeypatch.setattr("app.infra.pg.fetch", fake_fetch)
        assert await channel.retrieve(make_sub_question()) == []

    @pytest.mark.asyncio
    async def test_top_k_cap_fifty(self, make_channel, monkeypatch):
        channel, _ = make_channel(vector_top_k=1000)

        captured = {}

        async def fake_fetch(sql, *args):
            captured["limit"] = args[-1]
            return []

        monkeypatch.setattr("app.infra.pg.fetch", fake_fetch)
        await channel.retrieve(make_sub_question())
        # 安全上限来自 settings.rag.max_channel_top_k；SQL 多取一份用于父块配额裁剪。
        from app.config import get_settings

        assert captured["limit"] == (
            get_settings().rag.max_channel_top_k * vector_module._DIVERSITY_OVERFETCH
        )

    @pytest.mark.asyncio
    async def test_default_limit_when_non_positive(self, make_channel, monkeypatch):
        channel, _ = make_channel(vector_top_k=0)

        captured = {}

        async def fake_fetch(sql, *args):
            captured["limit"] = args[-1]
            return []

        monkeypatch.setattr("app.infra.pg.fetch", fake_fetch)
        await channel.retrieve(make_sub_question())
        assert captured["limit"] == 10 * vector_module._DIVERSITY_OVERFETCH


@pytest.mark.asyncio
async def test_embed_failure_records_last_error(monkeypatch):
    from app.rag.channels.vector import VectorRetrievalChannel

    channel = VectorRetrievalChannel()

    async def _boom(text):
        raise RuntimeError("embedding api down")

    monkeypatch.setattr(channel, "_embed", _boom)
    docs = await channel.retrieve(make_sub_question())
    assert docs == []
    assert "embedding" in channel.last_error


@pytest.mark.asyncio
async def test_embed_cache_key_includes_model(monkeypatch):
    """换 embedding 模型后不得复用旧模型的向量。"""
    import types as _types

    import app.rag.channels.vector as vector_module
    from app.rag.channels.vector import VectorRetrievalChannel

    calls = {"n": 0}

    class _FakeProvider:
        async def embed_batch(self, texts):
            calls["n"] += 1
            return [[0.1, 0.2] for _ in texts]

    channel = VectorRetrievalChannel()
    monkeypatch.setattr(channel, "_provider", _FakeProvider())
    monkeypatch.setattr(
        vector_module,
        "settings",
        _types.SimpleNamespace(llm=_types.SimpleNamespace(embedding_model="model-a")),
    )

    await channel._embed("同一句话")
    await channel._embed("同一句话")
    assert calls["n"] == 1

    monkeypatch.setattr(
        vector_module,
        "settings",
        _types.SimpleNamespace(llm=_types.SimpleNamespace(embedding_model="model-b")),
    )
    await channel._embed("同一句话")
    assert calls["n"] == 2


class TestEmbedCacheTtl:
    """TTL 过期后需重新调用 embedding API。"""

    @pytest.mark.asyncio
    async def test_expired_entry_reembedded(self, monkeypatch):
        import types as _types

        import app.rag.channels.vector as vector_module
        from app.rag.channels.vector import VectorRetrievalChannel

        calls = {"n": 0}

        class _FakeProvider:
            async def embed_batch(self, texts):
                calls["n"] += 1
                return [[0.1, 0.2] for _ in texts]

        channel = VectorRetrievalChannel()
        monkeypatch.setattr(channel, "_provider", _FakeProvider())
        monkeypatch.setattr(
            vector_module,
            "settings",
            _types.SimpleNamespace(
                llm=_types.SimpleNamespace(embedding_model="model-a"),
                rag=_types.SimpleNamespace(embedding_cache_ttl_seconds=60.0),
            ),
        )
        cache = LRUCache(maxsize=512, ttl=60.0)
        monkeypatch.setattr(vector_module, "_EMBED_CACHE", cache)
        monkeypatch.setattr(vector_module, "_inflight", {})

        await channel._embed("同一句话")
        assert calls["n"] == 1

        # 篡改缓存时间戳，模拟已过 TTL
        key = "model-a:同一句话"
        vec = cache.get(key)
        assert vec is not None
        with cache._lock:
            cache._data[key] = (vec, 0.0)

        await channel._embed("同一句话")
        assert calls["n"] == 2


class TestEmbedSingleFlight:
    """并发相同 query 只发一次 embedding 请求。"""

    @pytest.mark.asyncio
    async def test_concurrent_same_query_one_call(self, monkeypatch):
        import asyncio
        import types as _types

        import app.rag.channels.vector as vector_module
        from app.rag.channels.vector import VectorRetrievalChannel

        calls = {"n": 0}

        class _SlowFakeProvider:
            async def embed_batch(self, texts):
                calls["n"] += 1
                await asyncio.sleep(0.05)
                return [[0.1, 0.2] for _ in texts]

        channel = VectorRetrievalChannel()
        monkeypatch.setattr(channel, "_provider", _SlowFakeProvider())
        monkeypatch.setattr(
            vector_module,
            "settings",
            _types.SimpleNamespace(
                llm=_types.SimpleNamespace(embedding_model="model-a"),
                rag=_types.SimpleNamespace(embedding_cache_ttl_seconds=0.0),
            ),
        )
        monkeypatch.setattr(vector_module, "_EMBED_CACHE", LRUCache(maxsize=512))
        monkeypatch.setattr(vector_module, "_inflight", {})

        results = await asyncio.gather(channel._embed("同一句话"), channel._embed("同一句话"))
        assert results[0] == results[1] == [0.1, 0.2]
        assert calls["n"] == 1
        # 结束后 inflight 应清空
        assert vector_module._inflight == {}
