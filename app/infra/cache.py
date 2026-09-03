"""CachePort 的两个实现：RedisCache（跨进程）与 MemoryCache（进程内 LRU）。

RedisCache 每次调用都重新取 get_redis()，因此 Redis 不可用时异常照旧冒到调用方，
由调用方决定降级（embedding 缓存就是降级为直接请求）。
"""

from __future__ import annotations

import structlog

from app.common.lru import LRUCache

logger = structlog.get_logger(__name__)


class RedisCache:
    """把 bytes 原样存进 Redis，键空间由调用方负责。"""

    async def get(self, key: str) -> bytes | None:
        from app.infra.redis_lease import get_redis

        raw = await get_redis().get(key)
        if raw is None:
            return None
        return raw if isinstance(raw, bytes) else str(raw).encode("utf-8")

    async def set(self, key: str, value: bytes, *, ttl_seconds: int | None = None) -> None:
        from app.infra.redis_lease import get_redis

        await get_redis().set(key, value, ex=ttl_seconds)


class MemoryCache:
    """进程内 LRU 实现，用于本进程内复用与离线评测对照。"""

    def __init__(self, maxsize: int = 512, ttl_seconds: float | None = None) -> None:
        self._lru: LRUCache[str, bytes] = LRUCache(maxsize=maxsize, ttl=ttl_seconds)

    async def get(self, key: str) -> bytes | None:
        return self._lru.get(key)

    async def set(self, key: str, value: bytes, *, ttl_seconds: int | None = None) -> None:
        # LRUCache 只有实例级 TTL，单条覆盖不划算：首次写入时把实例 TTL 定下来，
        # 调用方传的 TTL 都是同一个量级（embedding 缓存 1 天 / 评测实验不设 TTL）。
        if ttl_seconds is not None and self._lru.ttl is None:
            self._lru.ttl = float(ttl_seconds)
        self._lru.set(key, value)


__all__ = ["MemoryCache", "RedisCache"]
