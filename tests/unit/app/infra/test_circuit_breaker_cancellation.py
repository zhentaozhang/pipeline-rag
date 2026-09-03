"""P0-8：熔断器失败归因。

``CancelledError`` 在 3.11+ 继承 ``BaseException``，但 ``CircuitBreaker.__aexit__`` 只按
``asyncio.TimeoutError`` 分流，其余一律记 failure —— 用户取消/任务撤销会推进熔断。
JEV 阈值 5/恢复 30s，误计数即 30s 内语义判定全跳过且无告警。这里固化两点：
1. 取消既不计失败也不计成功；
2. 熔断 OPEN 时 JEV 客户端必须记 metric（不再静默跳过）。
"""

from __future__ import annotations

import asyncio
import time

import pytest
from prometheus_client import REGISTRY

from app.infra.circuit_breaker import CircuitBreaker, CircuitBreakerConfig
from app.safety.enums import CircuitState
from app.safety.exceptions import CircuitBreakerException


def _sample(name, labels=None):
    return REGISTRY.get_sample_value(name, labels) or 0.0


def _result_count(service: str, result: str) -> float:
    return _sample(
        "safety_circuit_breaker_circuit_call_total", {"service": service, "result": result}
    )


def _breaker(name: str, threshold: int = 5, recovery: float = 30.0) -> CircuitBreaker:
    return CircuitBreaker(
        CircuitBreakerConfig(name=name, failure_threshold=threshold, recovery_timeout=recovery)
    )


class TestCancellationNotCounted:
    @pytest.mark.asyncio
    async def test_context_manager_cancel_does_not_trip_breaker(self):
        cb = _breaker("test_cancel_cm", threshold=2)
        before = _result_count("test_cancel_cm", "cancelled")
        for _ in range(5):
            with pytest.raises(asyncio.CancelledError):
                async with cb:
                    raise asyncio.CancelledError()
        assert cb.state == CircuitState.CLOSED
        assert cb._failure_count == 0
        assert _result_count("test_cancel_cm", "cancelled") == before + 5
        assert _result_count("test_cancel_cm", "failure") == 0.0

    @pytest.mark.asyncio
    async def test_call_path_cancel_does_not_trip_breaker(self):
        cb = _breaker("test_cancel_call", threshold=1)

        async def _target():
            raise asyncio.CancelledError()

        with pytest.raises(asyncio.CancelledError):
            await cb.call(_target)
        assert cb.state == CircuitState.CLOSED
        assert cb._failure_count == 0

    @pytest.mark.asyncio
    async def test_timeout_still_counted_as_failure(self):
        """回归：超时不得被"取消"分支一起吞掉（超时是真实依赖故障）。"""
        cb = _breaker("test_timeout_still_failure", threshold=1)
        # 3.11+ asyncio.TimeoutError 即内置 TimeoutError（熔断器仍按 "timeout" 归因）
        with pytest.raises(TimeoutError):
            async with cb:
                raise TimeoutError()
        assert cb.state == CircuitState.OPEN


class TestRealFailuresStillOpen:
    @pytest.mark.asyncio
    async def test_five_real_failures_open_breaker(self):
        cb = _breaker("test_five_failures", threshold=5, recovery=30.0)
        for _ in range(5):
            with pytest.raises(RuntimeError):
                async with cb:
                    raise RuntimeError("boom")
        assert cb.state == CircuitState.OPEN

    @pytest.mark.asyncio
    async def test_cancel_then_real_failures_needs_full_threshold(self):
        """取消不应"预支"失败次数：2 次取消 + 4 次失败 = 未达阈值 5。"""
        cb = _breaker("test_cancel_then_failure", threshold=5)
        for _ in range(2):
            with pytest.raises(asyncio.CancelledError):
                async with cb:
                    raise asyncio.CancelledError()
        for _ in range(4):
            with pytest.raises(RuntimeError):
                async with cb:
                    raise RuntimeError("boom")
        assert cb.state == CircuitState.CLOSED
        assert cb._failure_count == 4


class TestJevCircuitOpenVisibility:
    @pytest.mark.asyncio
    async def test_jev_client_records_circuit_open_metric(self):
        """熔断 OPEN 期间 JEV 调用必须记 metric，供告警/面板发现语义判定被跳过。"""
        from app.infra import jev_client as jev_module

        breaker = jev_module._jev_breaker
        saved = (breaker._state, breaker._failure_count, breaker._last_failure_time)
        try:
            breaker._state = CircuitState.OPEN
            breaker._last_failure_time = time.monotonic()  # 恢复时间未到 → 拒绝
            before_call = _sample("safety_jev_jev_call_total", {"outcome": "circuit_open"})
            before_degradation = _sample("degradation_total", {"reason": "jev_circuit_open"})
            with pytest.raises(CircuitBreakerException):
                await jev_module.get_jev_client().system_one(
                    state="s", questions={"q": {"type": "noul"}}
                )
            assert (
                _sample("safety_jev_jev_call_total", {"outcome": "circuit_open"}) == before_call + 1
            )
            assert (
                _sample("degradation_total", {"reason": "jev_circuit_open"})
                == before_degradation + 1
            )
        finally:
            breaker._state, breaker._failure_count, breaker._last_failure_time = saved
