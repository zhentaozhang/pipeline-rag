"""进程内 LRU 缓存（OrderedDict 访问序 + 可选 TTL + 线程安全）。

replace 掉的是各处手写的 FIFO 伪 LRU；坑的来龙去脉见
docs/engineering-notes.md「app/common/lru.py」。
"""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from typing import Generic, TypeVar, cast

K = TypeVar("K")
V = TypeVar("V")

_MISSING = object()


class LRUCache(Generic[K, V]):
    """按访问序淘汰的小型缓存（进程内、线程安全）。"""

    def __init__(self, maxsize: int = 512, ttl: float | None = None) -> None:
        self.maxsize = maxsize
        self.ttl = ttl
        self._data: OrderedDict[K, tuple[V, float]] = OrderedDict()
        self._lock = threading.Lock()
        self.hits = 0
        self.misses = 0

    def get(self, key: K) -> V | None:
        """取缓存值；过期或不存在返回 None。"""
        with self._lock:
            entry = self._data.get(key)
            if entry is None:
                self.misses += 1
                return None
            value, stored_at = entry
            if self.ttl is not None and (time.monotonic() - stored_at) >= self.ttl:
                del self._data[key]
                self.misses += 1
                return None
            # 真正的 LRU：命中即移到末尾（最近使用）
            self._data.move_to_end(key)
            self.hits += 1
            return value

    def peek(self, key: K) -> V | None:
        """只看不 touch（不改变访问序、不计命中）"""
        with self._lock:
            entry = self._data.get(key)
            if entry is None:
                return None
            value, stored_at = entry
            if self.ttl is not None and (time.monotonic() - stored_at) >= self.ttl:
                return None
            return value

    def set(self, key: K, value: V) -> None:
        with self._lock:
            if self.maxsize > 0:
                # 先按键删除再插入：已存在的 key 也应刷新到"最近使用"位置
                self._data.pop(key, None)
                while len(self._data) >= self.maxsize:
                    self._data.popitem(last=False)  # 淘汰最久未使用
            else:
                self._data.pop(key, None)
            self._data[key] = (value, time.monotonic())

    def get_or_set(self, key: K, factory: Callable[[], V]) -> V:
        """命中直接返回；未命中时调用 factory 并写入。

        注意：factory 在锁内执行，因此只适合廉价计算。需要网络/IO 的场景请用
        `get()` + `set()` 两次调用，避免持锁 await。
        """
        existing = self.get(key)
        if existing is not None:
            return existing
        value = factory()
        self.set(key, value)
        return value

    def pop(self, key: K) -> V | None:
        with self._lock:
            entry = self._data.pop(key, None)
        return None if entry is None else entry[0]

    def clear(self) -> None:
        with self._lock:
            self._data.clear()

    def prune_expired(self) -> int:
        """主动清理过期条目，返回清理数量（长时间运行的服务可周期性调用）"""
        if self.ttl is None:
            return 0
        now = time.monotonic()
        removed = 0
        with self._lock:
            for key in [k for k, (_, ts) in self._data.items() if (now - ts) >= self.ttl]:
                del self._data[key]
                removed += 1
        return removed

    def __len__(self) -> int:
        with self._lock:
            return len(self._data)

    def __contains__(self, key: object) -> bool:
        """是否存在**未过期**的条目。

        语义与 `get()` 一致但不计命中、不改访问序（同 `peek`）。存在的意义：
        缓存值本身可能就是 `None`（例如"某个章节提示在语料里查不到"），
        调用方需要区分"没查过"和"查过了，结果是 None"。
        """
        with self._lock:
            # 入参声明成 `object` 是刻意对齐 dict.__contains__ 的契约：任意对象都应能
            # 安全地问"在不在"，而不是抛 TypeError。dict.get 对不匹配的类型本身只返回
            # None（不抛），所以这里用 cast 表达"按 K 查表、查不到就是 None"即可。
            entry = self._data.get(cast("K", key))
            if entry is None:
                return False
            return not (self.ttl is not None and (time.monotonic() - entry[1]) >= self.ttl)

    def stats(self) -> dict[str, int | float | None]:
        with self._lock:
            total = self.hits + self.misses
            return {
                "size": len(self._data),
                "maxsize": self.maxsize,
                "ttl": self.ttl,
                "hits": self.hits,
                "misses": self.misses,
                "hit_rate": round(self.hits / total, 4) if total else 0.0,
            }
