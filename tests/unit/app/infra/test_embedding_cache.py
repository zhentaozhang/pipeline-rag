"""Embedding 缓存原语（app.infra.embedding_cache）：内容哈希键与序列化容错。

这里锁的是"缓存口径"——键随内容变、float32 定长打包、历史逗号格式仍可读。
口径变了线上会静默多花钱（每次重新嵌入），所以值得单独钉住。

缓存端口由调用方注入（CachePort）：下面统一用 MemoryCache 作第二个实现，
测的是缓存口径本身，不依赖 Redis 的 get/set 语义。
"""

import struct

from app.infra import embedding_cache
from app.infra.cache import MemoryCache


class _Provider:
    def __init__(self, vectors=None, fail: Exception | None = None):
        self.vectors = vectors or {}
        self.fail = fail
        self.calls: list[list[str]] = []

    async def embed_batch(self, texts):
        self.calls.append(list(texts))
        if self.fail is not None:
            raise self.fail
        return [self.vectors.get(t, [0.1, 0.2]) for t in texts]


class _BrokenCache:
    """读写都抛：模拟 Redis 挂掉（调用方应降级为直接嵌入）。"""

    async def get(self, key):
        raise RuntimeError("redis down")

    async def set(self, key, value, *, ttl_seconds=None):
        raise RuntimeError("redis down")


class TestContentKey:
    def test_same_text_same_key(self):
        assert embedding_cache.content_key("p:", "文本") == embedding_cache.content_key(
            "p:", "文本"
        )

    def test_different_text_different_key(self):
        assert embedding_cache.content_key("p:", "a") != embedding_cache.content_key("p:", "b")

    def test_prefix_is_preserved(self):
        assert embedding_cache.content_key("route:", "x").startswith("route:")


class TestSerialize:
    def test_round_trip_float32(self):
        raw = embedding_cache.serialize_embedding([0.5, -1.25, 3.0])
        assert len(raw) == 12
        assert embedding_cache.deserialize_embedding(raw) == [0.5, -1.25, 3.0]

    def test_reads_legacy_comma_string(self):
        assert embedding_cache.deserialize_embedding("0.1,0.2,0.3") == [0.1, 0.2, 0.3]

    def test_reads_legacy_comma_bytes(self):
        assert embedding_cache.deserialize_embedding(b"0.5,1.5") == [0.5, 1.5]

    def test_malformed_input_returns_none(self):
        assert embedding_cache.deserialize_embedding(None) is None
        assert embedding_cache.deserialize_embedding(b"") is None
        assert embedding_cache.deserialize_embedding("a,b") is None

    def test_non_multiple_of_four_bytes_is_rejected(self):
        assert embedding_cache.deserialize_embedding(struct.pack("<f", 1.0) + b"x") is None


class TestEmbedOneCached:
    async def test_provider_result_is_cached(self):
        cache = MemoryCache()
        provider = _Provider({"问题": [1.0, 2.0]})
        out = await embedding_cache.embed_one_cached(provider, "问题", cache=cache)
        assert out == [1.0, 2.0]
        key = embedding_cache.content_key(embedding_cache.ROUTE_EMBED_KEY_PREFIX, "问题")
        assert await cache.get(key) == embedding_cache.serialize_embedding([1.0, 2.0])

    async def test_cache_hit_skips_provider(self):
        cache = MemoryCache()
        key = embedding_cache.content_key(embedding_cache.ROUTE_EMBED_KEY_PREFIX, "问题")
        await cache.set(key, embedding_cache.serialize_embedding([9.0]))
        provider = _Provider()
        out = await embedding_cache.embed_one_cached(provider, "问题", cache=cache)
        assert out == [9.0]
        assert provider.calls == []

    async def test_provider_failure_returns_none(self):
        provider = _Provider(fail=RuntimeError("模型不可用"))
        assert await embedding_cache.embed_one_cached(provider, "问题", cache=MemoryCache()) is None

    async def test_cache_failure_still_returns_embedding(self):
        provider = _Provider({"问题": [3.0]})
        out = await embedding_cache.embed_one_cached(provider, "问题", cache=_BrokenCache())
        assert out == [3.0]


class TestEmbedManyCached:
    async def test_empty_input_short_circuits(self):
        assert await embedding_cache.embed_many_cached(_Provider(), [], cache=MemoryCache()) == []

    async def test_only_missing_entries_hit_provider(self):
        cache = MemoryCache()
        cached_key = embedding_cache.content_key(embedding_cache.ROUTE_EMBED_KEY_PREFIX, "a")
        await cache.set(cached_key, embedding_cache.serialize_embedding([7.0]))
        provider = _Provider({"b": [1.0], "c": [2.0]})
        out = await embedding_cache.embed_many_cached(provider, ["a", "b", "c"], cache=cache)
        assert out == [[7.0], [1.0], [2.0]]
        assert provider.calls == [["b", "c"]]

    async def test_batch_size_splits_provider_calls(self):
        provider = _Provider()
        await embedding_cache.embed_many_cached(
            provider, ["a", "b", "c"], batch_size=2, enabled=False, cache=MemoryCache()
        )
        assert provider.calls == [["a", "b"], ["c"]]

    async def test_disabled_skips_cache_write(self):
        cache = MemoryCache()
        out = await embedding_cache.embed_many_cached(
            _Provider(), ["a"], enabled=False, cache=cache
        )
        assert out == [[0.1, 0.2]]
        key = embedding_cache.content_key(embedding_cache.ROUTE_EMBED_KEY_PREFIX, "a")
        assert await cache.get(key) is None

    async def test_cache_failure_degrades_to_direct_embedding(self):
        out = await embedding_cache.embed_many_cached(_Provider(), ["a", "b"], cache=_BrokenCache())
        assert out == [[0.1, 0.2], [0.1, 0.2]]
