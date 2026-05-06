"""span 落盘批量接线：OBSERVABILITY_SPAN_STORE_BATCH_SIZE 必须真的决定分批大小。

原状：该配置项声明了（默认 50）但零读取，`MySQLTraceStore.save_spans` 一次性
把所有 span 塞进一条 executemany。RAG 多阶段 + supervisor 子问题能产生几十上百
个 span，单条语句既容易撞 `max_allowed_packet`，也让慢查询日志不可读。
"""

from __future__ import annotations

import pytest

from app.observability import storage as mod
from app.observability.models import SpanContext


class _FakeSpanSession:
    """记录每批 span 条数：save_spans 用 executemany 下发，params 即该批长度。"""

    def __init__(self) -> None:
        self.batches: list[int] = []

    async def execute(self, stmt, params=None):
        self.batches.append(len(params) if isinstance(params, list) else 1)
        return None


def _spans(count: int) -> list[SpanContext]:
    return [SpanContext(trace_id="t", span_id=f"s{i}", name=f"n{i}") for i in range(count)]


class TestChunked:
    def test_splits_into_contiguous_batches(self):
        items = list(range(7))
        assert [list(b) for b in mod._chunked(items, 3)] == [[0, 1, 2], [3, 4, 5], [6]]

    def test_empty_input_yields_no_batches(self):
        assert list(mod._chunked([], 10)) == []

    def test_size_larger_than_input_yields_one_batch(self):
        assert [list(b) for b in mod._chunked([1, 2], 10)] == [[1, 2]]


class TestSpanBatchSize:
    def test_reads_setting(self, monkeypatch):
        fake = type("S", (), {"observability": type("O", (), {"span_store_batch_size": 7})()})()
        monkeypatch.setattr("app.config.get_settings", lambda: fake)
        assert mod._span_batch_size() == 7

    @pytest.mark.parametrize("value", [0, -1, -100])
    def test_non_positive_falls_back_to_default(self, monkeypatch, value):
        """0 不能被解释成"无限制"：一次下发整条 SQL 正是要避免的事"""
        fake = type("S", (), {"observability": type("O", (), {"span_store_batch_size": value})()})()
        monkeypatch.setattr("app.config.get_settings", lambda: fake)
        assert mod._span_batch_size() == mod._DEFAULT_SPAN_BATCH_SIZE

    def test_unreadable_setting_falls_back(self, monkeypatch):
        def _boom():
            raise RuntimeError("config broken")

        monkeypatch.setattr("app.config.get_settings", _boom)
        assert mod._span_batch_size() == mod._DEFAULT_SPAN_BATCH_SIZE


class TestSaveSpansBatches:
    async def test_splits_120_spans_into_three_batches(self, monkeypatch):
        monkeypatch.setattr(mod, "_span_batch_size", lambda: 50)
        db = _FakeSpanSession()
        await mod.MySQLTraceStore(db).save_spans(_spans(120))  # type: ignore[arg-type]
        assert db.batches == [50, 50, 20]

    async def test_single_batch_when_under_limit(self, monkeypatch):
        monkeypatch.setattr(mod, "_span_batch_size", lambda: 50)
        db = _FakeSpanSession()
        await mod.MySQLTraceStore(db).save_spans(_spans(10))  # type: ignore[arg-type]
        assert db.batches == [10]

    async def test_empty_list_does_not_execute(self, monkeypatch):
        monkeypatch.setattr(mod, "_span_batch_size", lambda: 50)
        db = _FakeSpanSession()
        await mod.MySQLTraceStore(db).save_spans([])  # type: ignore[arg-type]
        assert db.batches == []

    async def test_batch_size_one_still_writes_everything(self, monkeypatch):
        """边界：配成 1 时不能丢行（分批实现最常见的 off-by-one）"""
        monkeypatch.setattr(mod, "_span_batch_size", lambda: 1)
        db = _FakeSpanSession()
        await mod.MySQLTraceStore(db).save_spans(_spans(5))  # type: ignore[arg-type]
        assert db.batches == [1, 1, 1, 1, 1]
