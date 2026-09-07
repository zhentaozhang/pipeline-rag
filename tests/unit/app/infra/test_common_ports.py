"""端口契约测试：两个实现都必须满足 app.common.ports 的 Protocol。

端口只有被两处实现同时满足时才有意义——这里做结构检查（实现是否仍有
get/set 形状），行为断言在 test_embedding_cache.py 里。
"""

import asyncio
from contextlib import asynccontextmanager

from app.common.ports import CachePort, SessionFactoryPort
from app.infra.cache import MemoryCache, RedisCache


def test_cache_implementations_satisfy_port():
    assert isinstance(RedisCache(), CachePort)
    assert isinstance(MemoryCache(), CachePort)


def test_memory_cache_round_trips_bytes():
    """MemoryCache 是 RedisCache 的可替换实现：未命中 None，命中回原 bytes。"""

    async def _check():
        cache = MemoryCache()
        assert await cache.get("k") is None
        await cache.set("k", b"v", ttl_seconds=5)
        assert await cache.get("k") == b"v"

    asyncio.run(_check())


def test_session_factory_satisfies_port():
    """第二个实现是测试里的假工厂：能用 async with factory() 取会话即可。"""

    class _Session:
        pass

    def factory():
        @asynccontextmanager
        async def _ctx():
            yield _Session()

        return _ctx()

    assert isinstance(factory, SessionFactoryPort)
