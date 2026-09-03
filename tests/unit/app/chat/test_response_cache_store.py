"""P0-13：response_cache.store() 此前恒跳过，缓存只读不写。

根因：store() 用 has_history(db, conversation_id) 判"该会话是否已有任何 exchange 行"，
而本轮 exchange 在生成前就已落库（service_executor.start_exchange + store.commit），
写缓存发生在生成之后 ⇒ 恒为 True ⇒ store 永远 return。
本文件锁定：按"本轮之前是否已有历史"判定 + 跳过原因指标可见。
"""

from __future__ import annotations

import pytest

import app.chat.response_cache as rc


class _FakeResult:
    def __init__(self, row):
        self._row = row

    def first(self):
        return self._row


class _FakeDb:
    """最小 SQL 替身：只回答"是否存在 exchange 行"这一类查询。

    - 不带排除条件的查询 → any_history（本轮 exchange 已落库时恒为 True）
    - 带 != 排除条件的查询 → prior_history（本轮之前是否还有别的 exchange）
    """

    def __init__(self, *, any_history: bool = False, prior_history: bool = False):
        self.any_history = any_history
        self.prior_history = prior_history
        self.statements: list[str] = []

    async def execute(self, stmt):
        sql = str(stmt)
        self.statements.append(sql)
        if "!=" in sql:
            return _FakeResult((1,) if self.prior_history else None)
        return _FakeResult((2,) if self.any_history else None)


class _FakeRedis:
    def __init__(self):
        self.sets: list[tuple] = []
        self.sadds: list[tuple] = []

    async def get(self, key):
        return None

    async def set(self, key, value, ex=None):
        self.sets.append((key, value, ex))

    async def sadd(self, key, *members):
        self.sadds.append((key, members))
        return len(members)

    async def expire(self, key, ttl):
        return True


def skip_count(reason: str) -> float:
    return rc._STORE_SKIPPED.labels(reason=reason)._value.get()


@pytest.mark.asyncio
async def test_store_writes_cache_when_only_current_exchange_exists(monkeypatch):
    """本轮 exchange 已落库，但它不是"历史"——写缓存必须真的发生（此前恒跳过）。"""
    redis = _FakeRedis()
    monkeypatch.setattr(rc, "get_redis", lambda: redis)
    db = _FakeDb(any_history=True, prior_history=False)
    before = skip_count("has_prior_history")

    await rc.store(db, "c1", "什么是 RAG", "auto", [], ['data: {"type": "done"}'], "答案")

    assert redis.sets, "本轮之前无历史时应写入缓存"
    assert skip_count("has_prior_history") == before
    # 排除本轮的判定确实执行过（查询里带排除条件）
    assert any("!=" in sql for sql in db.statements)


@pytest.mark.asyncio
async def test_store_skips_when_prior_exchange_exists(monkeypatch):
    """本轮之前已有历史 ⇒ 不写缓存（避免多轮上下文污染），且记录跳过原因。"""
    redis = _FakeRedis()
    monkeypatch.setattr(rc, "get_redis", lambda: redis)
    db = _FakeDb(any_history=True, prior_history=True)
    before = skip_count("has_prior_history")

    await rc.store(db, "c1", "问题", "auto", [], ['data: {"type": "done"}'], "答案")

    assert redis.sets == []
    assert skip_count("has_prior_history") == before + 1


@pytest.mark.asyncio
async def test_store_writes_when_no_exchange_row_at_all(monkeypatch):
    """没有任何 exchange 行（落库失败/延迟）⇒ 仍可写缓存，且不必再查排除条件。"""
    redis = _FakeRedis()
    monkeypatch.setattr(rc, "get_redis", lambda: redis)
    db = _FakeDb(any_history=False)

    await rc.store(db, "c1", "问题", "auto", [], ['data: {"type": "done"}'], "答案")

    assert redis.sets
    assert not any("!=" in sql for sql in db.statements)


@pytest.mark.asyncio
async def test_store_records_skip_reason_for_non_cacheable_mode(monkeypatch):
    """非确定性模式不写缓存，并记录 mode_not_cacheable；且不查库、不访问 Redis。"""
    redis = _FakeRedis()
    monkeypatch.setattr(rc, "get_redis", lambda: redis)
    db = _FakeDb(any_history=True)
    before = skip_count("mode_not_cacheable")

    await rc.store(db, "c1", "问题", "agent", [], ['data: {"type": "done"}'], "答案")

    assert redis.sets == []
    assert db.statements == []
    assert skip_count("mode_not_cacheable") == before + 1


@pytest.mark.asyncio
async def test_store_uses_explicit_exchange_id_without_latest_query(monkeypatch):
    """调用方显式传入本轮 exchange id 时，不再额外查"最新 exchange"。"""
    redis = _FakeRedis()
    monkeypatch.setattr(rc, "get_redis", lambda: redis)
    db = _FakeDb(any_history=True, prior_history=False)

    def _boom(*args, **kwargs):
        raise AssertionError("显式传入 exchange_id 时不应再查最新行")

    monkeypatch.setattr(rc, "latest_exchange_id", _boom)

    await rc.store(
        db, "c1", "问题", "auto", [], ['data: {"type": "done"}'], "答案", exchange_id=7
    )
    assert redis.sets
    assert any("!=" in sql for sql in db.statements)


@pytest.mark.asyncio
async def test_has_history_can_exclude_current_exchange():
    """has_history(exclude_exchange_id=...) 的查询必须真的带上排除条件。"""
    db = _FakeDb(any_history=True, prior_history=False)
    assert await rc.has_history(db, "c1", exclude_exchange_id=7) is False
    assert any("!=" in sql for sql in db.statements)

    db2 = _FakeDb(any_history=True, prior_history=True)
    assert await rc.has_history(db2, "c1", exclude_exchange_id=7) is True


@pytest.mark.asyncio
async def test_latest_exchange_id_reads_newest_row():
    db = _FakeDb(any_history=True)
    assert await rc.latest_exchange_id(db, "c1") == 2
    assert any("ORDER BY" in sql.upper() for sql in db.statements)
