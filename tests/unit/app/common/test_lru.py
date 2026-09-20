"""app/common/lru.py 测试。

这个类的存在理由是"手写 dict 缓存的淘汰其实是 FIFO"。所以除了常规命中/过期，
必须显式验证 get() 会 touch 顺序、peek() 不会。
"""

from __future__ import annotations

import threading
import time

import pytest

from app.common.lru import LRUCache


class TestBasic:
    def test_set_get(self):
        cache: LRUCache[str, int] = LRUCache(maxsize=4)
        cache.set("a", 1)
        assert cache.get("a") == 1

    def test_missing_returns_none(self):
        cache: LRUCache[str, int] = LRUCache(maxsize=4)
        assert cache.get("nope") is None

    def test_overwrite(self):
        cache: LRUCache[str, int] = LRUCache(maxsize=4)
        cache.set("a", 1)
        cache.set("a", 2)
        assert cache.get("a") == 2
        assert len(cache) == 1

    def test_len_and_clear(self):
        cache: LRUCache[str, int] = LRUCache(maxsize=4)
        cache.set("a", 1)
        cache.set("b", 2)
        assert len(cache) == 2
        cache.clear()
        assert len(cache) == 0

    def test_pop(self):
        cache: LRUCache[str, int] = LRUCache(maxsize=4)
        cache.set("a", 1)
        assert cache.pop("a") == 1
        assert cache.pop("a") is None


class TestEviction:
    def test_evicts_least_recently_used(self):
        cache: LRUCache[str, int] = LRUCache(maxsize=3)
        cache.set("a", 1)
        cache.set("b", 2)
        cache.set("c", 3)
        cache.get("a")  # touch a → b 变成最旧
        cache.set("d", 4)
        assert cache.get("b") is None, "应淘汰 b（最久未使用）而不是 a"
        assert cache.get("a") == 1
        assert cache.get("c") == 3
        assert cache.get("d") == 4

    def test_fifo_would_evict_differently(self):
        """反证：纯 FIFO 会淘汰 a。这条断言的存在就是为了防止退回 FIFO。"""
        cache: LRUCache[str, int] = LRUCache(maxsize=2)
        cache.set("a", 1)
        cache.set("b", 2)
        cache.get("a")
        cache.set("c", 3)
        assert cache.get("a") == 1
        assert cache.get("b") is None

    def test_peek_does_not_touch(self):
        cache: LRUCache[str, int] = LRUCache(maxsize=2)
        cache.set("a", 1)
        cache.set("b", 2)
        assert cache.peek("a") == 1  # 不改变顺序
        cache.set("c", 3)
        assert cache.get("a") is None, "peek 不应影响淘汰顺序"

    def test_maxsize_zero_disables_eviction(self):
        cache: LRUCache[str, int] = LRUCache(maxsize=0)
        for i in range(50):
            cache.set(str(i), i)
        assert len(cache) == 50


class TestTTL:
    def test_expires(self):
        cache: LRUCache[str, int] = LRUCache(maxsize=4, ttl=0.01)
        cache.set("a", 1)
        time.sleep(0.02)
        assert cache.get("a") is None

    def test_not_expired(self):
        cache: LRUCache[str, int] = LRUCache(maxsize=4, ttl=60)
        cache.set("a", 1)
        assert cache.get("a") == 1

    def test_prune_expired_returns_count(self):
        cache: LRUCache[str, int] = LRUCache(maxsize=8, ttl=0.01)
        cache.set("a", 1)
        cache.set("b", 2)
        time.sleep(0.02)
        assert cache.prune_expired() == 2
        assert len(cache) == 0

    def test_prune_keeps_live_entries(self):
        cache: LRUCache[str, int] = LRUCache(maxsize=8, ttl=60)
        cache.set("a", 1)
        assert cache.prune_expired() == 0
        assert cache.get("a") == 1

    def test_ttl_disabled(self):
        cache: LRUCache[str, int] = LRUCache(maxsize=4, ttl=None)
        cache.set("a", 1)
        assert cache.get("a") == 1


class TestGetOrSet:
    def test_calls_factory_once(self):
        cache: LRUCache[str, int] = LRUCache(maxsize=4)
        calls = []

        def factory() -> int:
            calls.append(1)
            return 42

        assert cache.get_or_set("k", factory) == 42
        assert cache.get_or_set("k", factory) == 42
        assert len(calls) == 1

    def test_does_not_cache_none_from_factory(self):
        cache: LRUCache[str, int | None] = LRUCache(maxsize=4)
        assert cache.get_or_set("k", lambda: None) is None
        # 下一次仍会调用工厂（None 不被当作有效缓存值）
        assert cache.get_or_set("k", lambda: 7) == 7


class TestStats:
    def test_hit_rate(self):
        cache: LRUCache[str, int] = LRUCache(maxsize=4)
        cache.set("a", 1)
        cache.get("a")
        cache.get("a")
        cache.get("missing")
        stats = cache.stats()
        assert stats["hits"] == 2
        assert stats["misses"] == 1
        assert stats["size"] == 1
        assert stats["maxsize"] == 4
        # stats() 把 hit_rate 四舍五入到 4 位，便于直接打日志
        assert stats["hit_rate"] == pytest.approx(round(2 / 3, 4))

    def test_hit_rate_when_empty(self):
        assert LRUCache(maxsize=4).stats()["hit_rate"] == 0.0


class TestThreadSafety:
    def test_concurrent_writes_do_not_exceed_maxsize(self):
        cache: LRUCache[int, int] = LRUCache(maxsize=64)

        def worker(base: int) -> None:
            for i in range(200):
                cache.set(base + i, i)
                cache.get(base + i)

        threads = [threading.Thread(target=worker, args=(n * 1000,)) for n in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert len(cache) <= 64


class TestContains:
    def test_reports_present_key(self):
        cache: LRUCache[str, int] = LRUCache(maxsize=4)
        cache.set("a", 1)
        assert "a" in cache
        assert "b" not in cache

    def test_none_value_is_still_a_hit(self):
        """缓存 None 是有意义的（"查过了，没有"），必须能和"没查过"区分开。"""
        cache: LRUCache[str, int | None] = LRUCache(maxsize=4)
        cache.set("a", None)
        assert "a" in cache
        assert cache.peek("a") is None
        assert cache.get("a") is None

    def test_expired_key_not_contained(self):
        cache: LRUCache[str, int] = LRUCache(maxsize=4, ttl=0.01)
        cache.set("a", 1)
        time.sleep(0.02)
        assert "a" not in cache

    def test_does_not_affect_lru_order(self):
        cache: LRUCache[str, int] = LRUCache(maxsize=2)
        cache.set("a", 1)
        cache.set("b", 2)
        assert "a" in cache
        cache.set("c", 3)
        assert cache.get("a") is None, "`in` 不应 touch 访问序"
