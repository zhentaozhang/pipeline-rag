"""Embedding 缓存原语：内容哈希键 + float32 序列化 + cache-aside。

缓存读写走 app.common.ports.CachePort，生产实现是 RedisCache（跨进程），
测试可注入 MemoryCache。Redis 不可用时静默降级为直接调 embedding。
搬出 route_repository 的原因与口径约定见 docs/engineering-notes.md「app/infra/embedding_cache.py」。
"""

from __future__ import annotations

import contextlib
import hashlib
import struct

import structlog

from app.common.ports import CachePort
from app.infra.cache import RedisCache

logger = structlog.get_logger(__name__)

# 候选 route_text 批量向量化的分片大小：一次 API 调用 10 条，避免单请求过大。
EMBEDDING_BATCH_SIZE = 10
# 路由向量的缓存生存期：一天。route_text 是文档/画像的纯函数，长 TTL 是安全的。
EMBEDDING_CACHE_TTL_SECONDS = 86400
ROUTE_EMBED_KEY_PREFIX = "pipeline_rag:route_embed:"


def content_key(prefix: str, text: str) -> str:
    """内容哈希缓存键（query 与候选共用，内容变即换键）。"""
    return prefix + hashlib.sha1(text.encode("utf-8")).hexdigest()


def serialize_embedding(emb: list[float]) -> bytes:
    return struct.pack(f"<{len(emb)}f", *emb)


def deserialize_embedding(raw: bytes | str | None) -> list[float] | None:
    """反序列化；任何畸形输入返回 None（调用方据此重新嵌入）。"""
    if not raw:
        return None
    if isinstance(raw, str):
        try:
            return [float(x) for x in raw.split(",") if x]
        except Exception:  # 缓存值格式不识别（旧版本写入）按未命中处理
            return None
    if isinstance(raw, bytes):
        if b"," in raw:
            try:
                return [float(x) for x in raw.decode("utf-8").split(",") if x]
            except Exception:  # bytes 解码失败继续尝试二进制格式
                return None
        try:
            count = len(raw) // 4
            if count * 4 != len(raw):
                return None
            return list(struct.unpack(f"<{count}f", raw))
        except Exception:  # 二进制格式也失败时按未命中处理
            return None
    return None


async def embed_one_cached(
    provider,
    text: str,
    *,
    prefix: str = ROUTE_EMBED_KEY_PREFIX,
    ttl_seconds: int = EMBEDDING_CACHE_TTL_SECONDS,
    cache: CachePort | None = None,
) -> list[float] | None:
    """单条文本向量化，缓存命中即返回（省 ~300-800ms/轮）。

    Args:
        provider: 具备 embed_batch 的向量化实现。
        text: 待向量化文本，缓存键由内容哈希决定。
        prefix: 键前缀，区分路由向量与查询向量等命名空间。
        ttl_seconds: 缓存生存期，仅 RedisCache 生效。
        cache: 缓存端口；None 用 RedisCache，测试可注入 MemoryCache。

    Returns:
        向量；provider 失败返回 None，调用方据此降级为无向量。
    """
    store: CachePort = cache or RedisCache()
    key = content_key(prefix, text)
    try:
        cached = await store.get(key)
        if cached:
            emb = deserialize_embedding(cached)
            if emb is not None:
                return emb
    except Exception:  # 缓存读写失败降级为直接请求 embedding 服务
        pass  # 缓存不可用时直接调 API

    try:
        embeddings = await provider.embed_batch([text])
        query_embedding = embeddings[0] if embeddings else None
        if query_embedding:
            with contextlib.suppress(Exception):
                await store.set(key, serialize_embedding(query_embedding), ttl_seconds=ttl_seconds)
        return query_embedding
    except Exception:
        logger.warning("Route embedding failed for text", exc_info=True)
        return None


async def embed_many_cached(
    provider,
    texts: list[str],
    *,
    enabled: bool = True,
    prefix: str = ROUTE_EMBED_KEY_PREFIX,
    ttl_seconds: int = EMBEDDING_CACHE_TTL_SECONDS,
    batch_size: int = EMBEDDING_BATCH_SIZE,
    cache: CachePort | None = None,
) -> list[list[float] | None]:
    """批量向量化，内容哈希 cache-aside（稳态免重复嵌入）。

    Args:
        provider: 具备 embed_batch 的向量化实现。
        texts: 待向量化文本，返回顺序与输入一致。
        enabled: False 时跳过缓存读写，便于对照带缓存与不带缓存的差异。
        prefix / ttl_seconds / batch_size: 键前缀、生存期、单次调用条数上限。
        cache: 缓存端口；None 用 RedisCache。

    Returns:
        与 texts 等长的列表，失败位置为 None。
    """
    if not texts:
        return []
    store: CachePort = cache or RedisCache()
    keys = [content_key(prefix, t) for t in texts]
    results: list[list[float] | None] = [None] * len(texts)
    cache_usable = enabled
    if enabled:
        try:
            for i, key in enumerate(keys):
                cached = await store.get(key)
                if cached:
                    results[i] = deserialize_embedding(cached)
        except Exception:
            logger.warning("Route candidate embedding cache read failed", exc_info=True)
            cache_usable = False
            results = [None] * len(texts)

    missing = [i for i, emb in enumerate(results) if emb is None]
    for start in range(0, len(missing), batch_size):
        chunk = missing[start : start + batch_size]
        embeddings = await provider.embed_batch([texts[i] for i in chunk])
        for offset, emb in enumerate(embeddings):
            idx = chunk[offset]
            results[idx] = emb
            if cache_usable and emb:
                with contextlib.suppress(Exception):
                    await store.set(keys[idx], serialize_embedding(emb), ttl_seconds=ttl_seconds)
    return results


__all__ = [
    "EMBEDDING_BATCH_SIZE",
    "EMBEDDING_CACHE_TTL_SECONDS",
    "ROUTE_EMBED_KEY_PREFIX",
    "content_key",
    "deserialize_embedding",
    "embed_many_cached",
    "embed_one_cached",
    "serialize_embedding",
]
