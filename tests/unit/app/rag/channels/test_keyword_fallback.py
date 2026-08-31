"""T21：ES 失败回落 PG 的成本与语义（S8）。

修复前的实际行为（`app/rag/channels/keyword.py:245-250`、`321-344`）：

1. ES 抛异常 **或** ES 零命中，都会执行
   `SELECT ... FROM pipeline_rag_document_embedding WHERE chunk_text LIKE '%词%' ...`；
   前导通配符无法走索引 → 全表扫描（含 embedding 列），且**没有语句超时**；
2. 该查询走 `app/infra/pg.py::fetch`，与向量通道共用同一个 `pg` 熔断器 →
   ES 抖动时这些慢查询会把 `pg` 熔断器打到 OPEN，**连带向量通道一起不可用**；
3. 回落 SQL 没有 `status` / `deprecated` / `doc_type` / 文档名 / 标签过滤，
   而 ES 主路径有 —— 同一份数据两条通道返回的可见集合不一致；
4. 失败后只写 `last_error`，没有指标，运维看不到"系统正在全表扫"。

本文件的契约：
- 回落必须有语句级超时，且超时/错误计入独立的 `pg_keyword_fallback` 熔断器；
- 熔断器 OPEN 时直接跳过回落（不为一个降级路径拖垮主链路）；
- 回落 SQL 的过滤条件必须与 ES 主路径对齐（字段名是 `doc_type`，不是 `docType`）；
- 每次回落都要留下 channel 指标状态。
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from app.config import get_settings
from app.contracts import SubQuestion
from app.rag.channels.keyword import KeywordRetrievalChannel

settings = get_settings()


class _FakeES:
    def __init__(self, *, hits=None, error: Exception | None = None):
        self._hits = hits or []
        self._error = error

    async def search(self, index, body):
        if self._error is not None:
            raise self._error
        return {"hits": {"hits": self._hits}}


def _sub_q(**kwargs) -> SubQuestion:
    base = {"index": 1, "text": "差旅住宿标准是多少", "tenant_id": "t1"}
    base.update(kwargs)
    return SubQuestion(**base)


@pytest.fixture()
def channel() -> KeywordRetrievalChannel:
    return KeywordRetrievalChannel()


@pytest.fixture()
def pg_calls():
    """替换 app.infra.pg.fetch，记录调用参数。"""
    calls: list[dict] = []

    async def _fake_fetch(sql, *args, **kwargs):
        calls.append({"sql": sql, "args": args, "kwargs": kwargs})
        return []

    with patch("app.infra.pg.fetch", _fake_fetch):
        yield calls


# ── 1. 超时必须下推到语句级 ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_fallback_passes_statement_timeout(channel, pg_calls) -> None:
    monkeypatch_timeout = 2.5
    settings.rag.keyword_pg_fallback_timeout_ms = int(monkeypatch_timeout * 1000)
    try:
        with patch("app.rag.channels.keyword.get_es", lambda: _FakeES(error=RuntimeError("down"))):
            await channel.retrieve(_sub_q())
    finally:
        settings.rag.keyword_pg_fallback_timeout_ms = 3000

    assert pg_calls, "回落查询没有被执行"
    assert pg_calls[0]["kwargs"].get("timeout") == pytest.approx(monkeypatch_timeout)


@pytest.mark.asyncio
async def test_fallback_timeout_is_reported_not_swallowed(pg_calls, channel) -> None:
    async def _slow(sql, *args, **kwargs):
        raise TimeoutError()

    with (
        patch("app.infra.pg.fetch", _slow),
        patch("app.rag.channels.keyword.get_es", lambda: _FakeES(error=RuntimeError("down"))),
    ):
        out = await channel.retrieve(_sub_q())

    assert out == []
    assert "timeout" in channel.last_error.lower()


# ── 2. 独立熔断器：降级路径不能拖垮 pg 主链路 ─────────────────────────


@pytest.mark.asyncio
async def test_breaker_opens_after_threshold_and_skips_pg(pg_calls, channel) -> None:
    from app.infra.circuit_breaker import CircuitBreaker, CircuitBreakerConfig

    breaker = CircuitBreaker(
        CircuitBreakerConfig(name="pg_keyword_fallback", failure_threshold=2, recovery_timeout=30.0)
    )

    async def _boom(sql, *args, **kwargs):
        raise RuntimeError("pg down")

    es_down = lambda: _FakeES(error=RuntimeError("x"))  # noqa: E731

    breaker_patch = patch("app.rag.channels.keyword._pg_fallback_breaker", breaker)
    breaker_patch.start()
    try:
        with (
            patch("app.infra.pg.fetch", _boom),
            patch("app.rag.channels.keyword.get_es", es_down),
        ):
            await channel.retrieve(_sub_q())
            await channel.retrieve(_sub_q())

        assert await breaker.is_available() is False, "连续失败后熔断器应打开"

        calls_before = len(pg_calls)
        with patch("app.rag.channels.keyword.get_es", es_down):
            out = await channel.retrieve(_sub_q())
    finally:
        breaker_patch.stop()

    assert out == []
    assert len(pg_calls) == calls_before, "熔断打开后不应再打 PG"
    assert "breaker" in channel.last_error.lower() or "open" in channel.last_error.lower()


# ── 3. 过滤条件必须与 ES 主路径对齐 ───────────────────────────────────


def test_fallback_sql_matches_es_filters(channel) -> None:
    sub_q = _sub_q(
        doc_type="policy",
        include_deprecated=False,
        document_name_hints=["差旅制度"],
        document_tag_hints=["财务"],
    )
    sql, _args = channel._build_fallback_sql(["差旅"], sub_q, 10)

    assert "doc_type" in sql, "PG 侧字段是 doc_type，不能照抄 ES 的 docType"
    assert "docType" not in sql
    assert "status" in sql
    assert "documentName" in sql
    assert "documentTags" in sql


def test_fallback_sql_status_filter_wins_over_deprecated_flag(channel) -> None:
    sub_q = _sub_q(status_filter="deprecated", include_deprecated=False)
    sql, args = channel._build_fallback_sql(["差旅"], sub_q, 10)
    assert "= 'deprecated'" in sql or "deprecated" in args


# ── 4. 零命中回落可关闭，且不留指标歧义 ──────────────────────────────


@pytest.mark.asyncio
async def test_zero_hit_fallback_can_be_disabled(pg_calls, channel) -> None:
    settings.rag.keyword_pg_fallback_enabled = False
    try:
        with patch("app.rag.channels.keyword.get_es", lambda: _FakeES(hits=[])):
            out = await channel.retrieve(_sub_q())
    finally:
        settings.rag.keyword_pg_fallback_enabled = True

    assert out == []
    assert pg_calls == []


@pytest.mark.asyncio
async def test_successful_fallback_records_channel_metric(pg_calls, channel) -> None:
    async def _rows(sql, *args, **kwargs):
        return [
            {
                "chunk_id": 1,
                "document_id": 2,
                "section_path": "差旅/住宿",
                "chunk_text": "一线城市住宿 600 元/晚",
                "document_name": "差旅制度",
                "similarity": 2.0,
            }
        ]

    with (
        patch("app.infra.pg.fetch", _rows),
        patch("app.rag.channels.keyword.get_es", lambda: _FakeES(error=RuntimeError("down"))),
    ):
        out = await channel.retrieve(_sub_q())

    assert len(out) == 1
    assert out[0].content.startswith("一线城市住宿")
    assert channel.last_error.startswith("elasticsearch query failed")


def test_statement_timeout_setting_exists() -> None:
    """配置项必须存在，运维才能在 ES 长期不可用时把回落彻底关掉/收紧。"""
    assert hasattr(settings.rag, "keyword_pg_fallback_timeout_ms")
    assert hasattr(settings.rag, "keyword_pg_fallback_failure_threshold")
    assert hasattr(settings.rag, "keyword_pg_fallback_recovery_seconds")


@pytest.mark.asyncio
async def test_asyncio_timeout_error_also_counted(pg_calls, channel) -> None:
    async def _slow(sql, *args, **kwargs):
        raise TimeoutError()

    with (
        patch("app.infra.pg.fetch", _slow),
        patch("app.rag.channels.keyword.get_es", lambda: _FakeES(error=RuntimeError("down"))),
    ):
        await channel.retrieve(_sub_q())

    assert "timeout" in channel.last_error.lower()


@pytest.mark.asyncio
async def test_fallback_uses_breaker_and_returns_empty_when_unavailable(channel) -> None:
    from app.infra.circuit_breaker import CircuitBreaker, CircuitBreakerConfig

    breaker = CircuitBreaker(CircuitBreakerConfig(name="pg_keyword_fallback", failure_threshold=1))
    await breaker.record_failure()

    fetch_mock = AsyncMock()
    with (
        patch("app.rag.channels.keyword._pg_fallback_breaker", breaker),
        patch("app.infra.pg.fetch", fetch_mock),
        patch("app.rag.channels.keyword.get_es", lambda: _FakeES(error=RuntimeError("x"))),
    ):
        out = await channel.retrieve(_sub_q())

    assert out == []
    fetch_mock.assert_not_called()
