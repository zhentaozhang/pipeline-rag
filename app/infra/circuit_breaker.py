"""
熔断器 Circuit Breaker

为每个外部服务（LLM / ES / PG / Redis）提供独立熔断保护。
状态机：CLOSED → OPEN → (timeout) → HALF_OPEN → CLOSED or OPEN

借鉴 PraisonAI 的 CircuitBreaker 设计模式，专注 async 场景。
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, ClassVar, Literal

import structlog

from app.common.exceptions import PipelineRAGBaseException
from app.infra.metrics import (
    CIRCUIT_CALL_TOTAL,
    CIRCUIT_CLOSED_TOTAL,
    CIRCUIT_DURATION,
    CIRCUIT_OPENED_TOTAL,
    CIRCUIT_STATE,
    _state_value,
)

logger = structlog.get_logger(__name__)

__all__ = [
    "CircuitBreaker",
    "CircuitBreakerConfig",
    "CircuitBreakerException",
    "CircuitBreakerRegistry",
    "CircuitState",
]


class CircuitState(StrEnum):
    """熔断器状态（与熔断器同模块：状态机属于 infra 原语，不属于安全检测层）"""

    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class CircuitBreakerException(PipelineRAGBaseException):
    """熔断器异常——服务暂时不可用"""


@dataclass
class CircuitBreakerConfig:
    """熔断器配置（每个服务独立）"""

    name: str
    failure_threshold: int = 5
    recovery_timeout: float = 60.0
    success_threshold: int = 2
    timeout: float = 30.0
    graceful_degradation: bool = True
    fallback: Callable[[], Any] | None = None


class CircuitBreaker:
    """熔断器——async context manager 模式"""

    def __init__(self, config: CircuitBreakerConfig) -> None:
        self._config = config
        self._state = CircuitState.CLOSED
        self._failure_count = 0
        self._success_count = 0
        self._last_failure_time = 0.0
        self._start_time = 0.0
        self._lock = asyncio.Lock()
        self._half_open_allowed_count = 0

    # ── 公开属性 ────────────────────────────────────────────────────────────

    @property
    def name(self) -> str:
        return self._config.name

    @property
    def state(self) -> CircuitState:
        return self._state

    async def is_available(self) -> bool:
        async with self._lock:
            return self._state != CircuitState.OPEN

    # ── 公开方法 ────────────────────────────────────────────────────────────

    async def record_success(self) -> None:
        """记录一次成功调用"""
        async with self._lock:
            if self._state == CircuitState.HALF_OPEN:
                self._success_count += 1
                if self._success_count >= self._config.success_threshold:
                    self._close()
            elif self._state == CircuitState.CLOSED:
                self._failure_count = 0

    async def record_failure(self) -> None:
        """记录一次失败调用"""
        async with self._lock:
            self._last_failure_time = time.monotonic()
            if self._state == CircuitState.HALF_OPEN:
                self._open()
                return
            self._failure_count += 1
            if self._failure_count >= self._config.failure_threshold:
                self._open()

    # ── async context manager ──────────────────────────────────────────────

    async def __aenter__(self) -> CircuitBreaker:
        allowed = await self._should_allow()
        if not allowed:
            CIRCUIT_CALL_TOTAL.labels(service=self.name, result="rejected").inc()
            msg = f"{self.name} service is unavailable (circuit open)"
            raise CircuitBreakerException(50301, msg)
        self._start_time = time.monotonic()
        return self

    async def call(
        self,
        func: Any,
        *args: Any,
        fallback: Any | None = None,
        **kwargs: Any,
    ) -> Any:
        """执行受保护的异步调用。熔断开启时优先执行 fallback 替代主体。"""
        effective_fallback = fallback or self._config.fallback
        allowed = await self._should_allow()
        if not allowed:
            CIRCUIT_CALL_TOTAL.labels(service=self.name, result="rejected").inc()
            if self._config.graceful_degradation and effective_fallback:
                start = time.monotonic()
                CIRCUIT_CALL_TOTAL.labels(service=self.name, result="fallback").inc()
                res = await effective_fallback(*args, **kwargs)
                CIRCUIT_DURATION.labels(service=self.name, result="fallback").observe(
                    time.monotonic() - start
                )
                return res
            msg = f"{self.name} service is unavailable (circuit open)"
            raise CircuitBreakerException(50301, msg)

        start = time.monotonic()
        try:
            res = await func(*args, **kwargs)
            elapsed = time.monotonic() - start
            CIRCUIT_CALL_TOTAL.labels(service=self.name, result="success").inc()
            CIRCUIT_DURATION.labels(service=self.name, result="success").observe(elapsed)
            await self.record_success()
            return res
        except asyncio.CancelledError:
            # P0-8: 取消不是依赖故障——不计失败、不触发 fallback 替代，只记观测指标后透传
            CIRCUIT_CALL_TOTAL.labels(service=self.name, result="cancelled").inc()
            CIRCUIT_DURATION.labels(service=self.name, result="cancelled").observe(
                time.monotonic() - start
            )
            raise
        except Exception as exc:
            elapsed = time.monotonic() - start
            if isinstance(exc, asyncio.TimeoutError):
                CIRCUIT_CALL_TOTAL.labels(service=self.name, result="timeout").inc()
                CIRCUIT_DURATION.labels(service=self.name, result="timeout").observe(elapsed)
            else:
                CIRCUIT_CALL_TOTAL.labels(service=self.name, result="failure").inc()
                CIRCUIT_DURATION.labels(service=self.name, result="failure").observe(elapsed)
            await self.record_failure()
            if self._config.graceful_degradation and effective_fallback:
                f_start = time.monotonic()
                CIRCUIT_CALL_TOTAL.labels(service=self.name, result="fallback").inc()
                res = await effective_fallback(*args, **kwargs)
                CIRCUIT_DURATION.labels(service=self.name, result="fallback").observe(
                    time.monotonic() - f_start
                )
                return res
            raise

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: Any,
    ) -> Literal[False]:
        """恒返回 False：熔断器只记录成败，绝不吞掉异常。

        返回类型标注为 ``Literal[False]``（而非 ``bool``）让 mypy 明确知道异常
        不会被抑制，从而 ``async with breaker: return ...`` 这类写法不会被误报
        "Missing return statement"。

        失败归因（P0-8）：``asyncio.CancelledError`` 是取消而非依赖故障——既不计失败
        也不计成功；超时仍计失败（它是真实的依赖故障）。
        """
        elapsed = time.monotonic() - getattr(self, "_start_time", time.monotonic())
        if exc_type is not None:
            if issubclass(exc_type, asyncio.CancelledError):
                # P0-8: 3.11+ CancelledError 继承 BaseException，此前落进下面的 failure 分支
                # ⇒ 用户取消/任务撤销被当成依赖故障推进熔断（JEV 5 次即 OPEN 30s，语义判定
                # 全跳过）。取消既不计失败也不计成功，只单独计数以便观测。
                CIRCUIT_CALL_TOTAL.labels(service=self.name, result="cancelled").inc()
                CIRCUIT_DURATION.labels(service=self.name, result="cancelled").observe(elapsed)
                return False  # 取消不计失败也不计成功，直接透传异常
            if issubclass(exc_type, asyncio.TimeoutError):
                CIRCUIT_CALL_TOTAL.labels(service=self.name, result="timeout").inc()
                CIRCUIT_DURATION.labels(service=self.name, result="timeout").observe(elapsed)
            else:
                CIRCUIT_CALL_TOTAL.labels(service=self.name, result="failure").inc()
                CIRCUIT_DURATION.labels(service=self.name, result="failure").observe(elapsed)
            await self.record_failure()
        else:
            CIRCUIT_CALL_TOTAL.labels(service=self.name, result="success").inc()
            CIRCUIT_DURATION.labels(service=self.name, result="success").observe(elapsed)
            await self.record_success()
        return False

    # ── 内部方法 ────────────────────────────────────────────────────────────

    async def _should_allow(self) -> bool:
        async with self._lock:
            if self._state == CircuitState.CLOSED:
                return True
            if self._state == CircuitState.OPEN:
                if self._should_attempt_reset():
                    self._state = CircuitState.HALF_OPEN
                    self._success_count = 0
                    self._half_open_allowed_count = 1
                    return True
                return False
            # HALF_OPEN: 限制探针数量不超过 success_threshold
            if self._half_open_allowed_count < self._config.success_threshold:
                self._half_open_allowed_count += 1
                return True
            return False

    def _should_attempt_reset(self) -> bool:
        elapsed = time.monotonic() - self._last_failure_time
        return elapsed >= self._config.recovery_timeout

    def _open(self) -> None:
        self._state = CircuitState.OPEN
        self._half_open_allowed_count = 0
        CIRCUIT_OPENED_TOTAL.labels(service=self.name).inc()
        CIRCUIT_STATE.labels(service=self.name).set(_state_value("open"))
        logger.warning("circuit_breaker_opened", service=self.name)

    def _close(self) -> None:
        self._state = CircuitState.CLOSED
        self._failure_count = 0
        self._success_count = 0
        self._half_open_allowed_count = 0
        CIRCUIT_CLOSED_TOTAL.labels(service=self.name).inc()
        CIRCUIT_STATE.labels(service=self.name).set(_state_value("closed"))
        logger.info("circuit_breaker_closed", service=self.name)

    def reset(self) -> None:
        """复位到 CLOSED 并清零计数（运维手动复位 / 测试隔离用，不改配置）。"""
        self._state = CircuitState.CLOSED
        self._failure_count = 0
        self._success_count = 0
        self._half_open_allowed_count = 0
        self._last_failure_time = 0.0
        self._start_time = 0.0


class CircuitBreakerRegistry:
    """全局熔断器注册表"""

    _breakers: ClassVar[dict[str, CircuitBreaker]] = {}

    @classmethod
    def get(cls, name: str) -> CircuitBreaker | None:
        return cls._breakers.get(name)

    @classmethod
    def get_or_register(
        cls, name: str, config: CircuitBreakerConfig | None = None
    ) -> CircuitBreaker:
        existing = cls.get(name)
        if existing:
            return existing
        cfg = config or CircuitBreakerConfig(name=name)
        breaker = CircuitBreaker(cfg)
        cls._breakers[name] = breaker
        return breaker

    @classmethod
    def all_states(cls) -> dict[str, CircuitState]:
        return {name: breaker.state for name, breaker in cls._breakers.items()}

    @classmethod
    def reset_all(cls) -> None:
        """就地复位所有熔断器（用于测试）。

        注意：**不能** `clear()` 字典 —— 各模块在 import 时就持有 breaker 对象引用
        （例如 ``app/rag/channels/keyword.py`` 的 ``_pg_fallback_breaker``），
        清空注册表只会让这些引用变成"没人管的 OPEN 对象"，测试间继续互相污染。
        """
        for breaker in list(cls._breakers.values()):
            breaker.reset()
