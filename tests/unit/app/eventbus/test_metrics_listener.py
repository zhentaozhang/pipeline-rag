"""事件总线默认监听者：把对话事件翻译成 Prometheus 指标 + 结构化日志。

补测动机（第四轮 P1）：`app/eventbus/listeners/metrics_listener.py` 覆盖率 0%。
这段代码是"事件总线只发不收"这个历史问题的唯一修复点——一旦它悄悄失效，
所有对话结束事件又会变回纯开销，而且没有任何报错。
"""

from __future__ import annotations

import pytest
from prometheus_client import REGISTRY

from app.eventbus.bus import EventBus
from app.eventbus.events import (
    ConversationCancelledPayload,
    ConversationCompletedPayload,
    ConversationFailedPayload,
    Event,
    MemorySavedPayload,
)
from app.eventbus.listeners import metrics_listener


def _hist_count(name: str, labels: dict[str, str] | None = None) -> float:
    """读直方图 `_count` 样本（prometheus_client 对 Histogram 不暴露 ._value）"""
    return REGISTRY.get_sample_value(f"{name}_count", labels or {}) or 0.0


def _counter(name: str, labels: dict[str, str]) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


class TestCompletedListener:
    async def test_observes_duration_and_logs(self):
        before = _hist_count("exchange_duration_seconds")
        event = Event(
            name="conversation.completed",
            payload=ConversationCompletedPayload(
                exchange_id=7, turn_status=1, total_tokens=321, total_duration_ms=4321
            ),
        )
        await metrics_listener._on_conversation_completed(event)
        assert _hist_count("exchange_duration_seconds") == pytest.approx(before + 1)

    async def test_duration_converted_to_seconds(self):
        """ms → s 的除以 1000 不能漏：漏了直方图会全部落到 +Inf 桶里，P95 失真"""
        before = _hist_count("exchange_duration_seconds")
        event = Event(
            name="conversation.completed",
            payload=ConversationCompletedPayload(
                exchange_id=1, turn_status=1, total_tokens=0, total_duration_ms=3000
            ),
        )
        await metrics_listener._on_conversation_completed(event)
        # 3s 落在 (1, 3] 桶；若误用 3000s，只会落 +Inf，3s 桶计数不变
        bucket = REGISTRY.get_sample_value("exchange_duration_seconds_bucket", {"le": "3.0"})
        assert _hist_count("exchange_duration_seconds") == pytest.approx(before + 1)
        assert bucket is not None and bucket >= 1

    async def test_zero_duration_allowed(self):
        """总耗时为 0（极快返回 / 测试环境）不能让 observe 抛错"""
        event = Event(
            name="conversation.completed",
            payload=ConversationCompletedPayload(
                exchange_id=2, turn_status=1, total_tokens=0, total_duration_ms=0
            ),
        )
        await metrics_listener._on_conversation_completed(event)


class TestFailureListeners:
    async def test_failed_increments_counter(self):
        before = _counter("exchange_end_total", {"status": "failed"})
        event = Event(
            name="conversation.failed",
            payload=ConversationFailedPayload(exchange_id=9, error="boom"),
        )
        await metrics_listener._on_conversation_failed(event)
        assert _counter("exchange_end_total", {"status": "failed"}) == pytest.approx(before + 1)

    async def test_cancelled_increments_counter(self):
        before = _counter("exchange_end_total", {"status": "cancelled"})
        event = Event(
            name="conversation.cancelled",
            payload=ConversationCancelledPayload(exchange_id=10),
        )
        await metrics_listener._on_conversation_cancelled(event)
        assert _counter("exchange_end_total", {"status": "cancelled"}) == pytest.approx(before + 1)

    async def test_failed_does_not_touch_cancelled(self):
        before = _counter("exchange_end_total", {"status": "cancelled"})
        event = Event(
            name="conversation.failed",
            payload=ConversationFailedPayload(exchange_id=11, error="x"),
        )
        await metrics_listener._on_conversation_failed(event)
        assert _counter("exchange_end_total", {"status": "cancelled"}) == pytest.approx(before)


class TestMemorySaved:
    async def test_memory_saved_is_log_only(self):
        """memory.saved 只记日志，不应污染任何计数器"""
        before = _hist_count("exchange_duration_seconds")
        event = Event(
            name="memory.saved",
            payload=MemorySavedPayload(conversation_id="c1", exchange_id=3),
        )
        await metrics_listener._on_memory_saved(event)
        assert _hist_count("exchange_duration_seconds") == pytest.approx(before)


class TestRegisterListeners:
    def test_registers_all_four_topics(self, monkeypatch):
        fake = EventBus()
        monkeypatch.setattr(metrics_listener, "bus", fake)
        metrics_listener.register_listeners()
        assert set(fake._listeners) == {
            "conversation.completed",
            "conversation.failed",
            "conversation.cancelled",
            "memory.saved",
        }

    async def test_end_to_end_through_bus(self, monkeypatch):
        """经 bus.emit 走一遍：事件真的被消费，而不是只在自己单测里能跑"""
        fake = EventBus()
        monkeypatch.setattr(metrics_listener, "bus", fake)
        metrics_listener.register_listeners()

        before = _counter("exchange_end_total", {"status": "failed"})
        await fake.emit(
            Event(
                name="conversation.failed",
                payload=ConversationFailedPayload(exchange_id=12, error="e"),
            )
        )
        assert _counter("exchange_end_total", {"status": "failed"}) == pytest.approx(before + 1)
