"""跨实现边界的最小 Protocol（端口）。

只抽「已经存在两个实现、且调用方需要替换」的边界。一个 adapter 是假想 seam，
两个才是真 seam——所以这里只有两个端口，没有更多。

CachePort
    RedisCache（app/infra/cache.py，跨进程）与 MemoryCache（同模块，进程内 LRU）
    是同一套 get/set 语义的两个实现；embedding 缓存与评测对照实验都靠它切换。

SessionFactoryPort
    真实实现是 app.db.session.get_session_factory() 返回的 async_sessionmaker；
    测试里的 FakeSession 工厂是第二个实现（用 async with factory() 拿会话）。

其余边界（embedding provider、graph 查询、tracer）已有各自的域内 Protocol 或 ABC，
不要往这里搬。
"""

from __future__ import annotations

from contextlib import AbstractAsyncContextManager
from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class CachePort(Protocol):
    """字节缓存：只承诺 get/set，不承诺淘汰策略与持久性。"""

    async def get(self, key: str) -> bytes | None:
        """取缓存值；未命中或已过期返回 None。"""
        ...

    async def set(self, key: str, value: bytes, *, ttl_seconds: int | None = None) -> None:
        """写缓存值；ttl_seconds 为 None 表示不设过期。"""
        ...


@runtime_checkable
class SessionFactoryPort(Protocol):
    """会话工厂：调用一次返回一个异步上下文管理器，退出时自动关闭会话。"""

    def __call__(self) -> AbstractAsyncContextManager[Any]:
        """返回一个可用于 async with 的会话上下文。"""
        ...


__all__ = ["CachePort", "SessionFactoryPort"]
