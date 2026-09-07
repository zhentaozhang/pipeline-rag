"""启动自检（B1-5）：把"配错了要跑挂才发现"的配置在启动时就判掉。

两类结论：
- fatal：配置组合必然让功能不可用（ES 索引名不合法会直接 400、overlap >= chunk_size
  会让递归切分无法前进、续期间隔 >= 租约 TTL 会让锁在自己手里过期）
- warning：违背设计耦合但还能跑（僵尸轮次阈值小于 SSE 断线续传缓冲 TTL）

存在的理由：这些错误原先都要等到第一次上传/第一轮对话才暴露，且暴露成业务异常，
排查成本远高于启动时一句日志。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

import structlog

logger = structlog.get_logger(__name__)

# SSE 断线续传缓冲 TTL（app/api/chat_stream.py 的 _BUFFER_TTL_S=180）：
# 僵尸轮次阈值低于它，会把"客户端刚断线、正在续传"的轮次误判成卡死。
_SSE_BUFFER_TTL_SECONDS = 180

_ES_INDEX_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_\-.]*$")


class SettingsSelfCheckError(RuntimeError):
    """启动自检发现致命配置组合。"""


@dataclass(frozen=True)
class CheckResult:
    fatal: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()

    def raise_if_fatal(self) -> None:
        if self.fatal:
            raise SettingsSelfCheckError("配置自检未通过：" + "；".join(self.fatal))


def _check_es_index_name(env_name: str, value: str) -> str | None:
    if not value:
        return f"{env_name} 为空（ES 索引名不能为空；留空应回落到 es.index_prefix 派生）"
    if len(value) > 255:
        return f"{env_name} 过长（{len(value)} > 255 字符）"
    if not _ES_INDEX_NAME_RE.match(value):
        # ES 硬性要求：小写、不能以 _ - 开头、不能含空格与特殊字符
        return (
            f"{env_name}={value!r} 不是合法的 ES 索引名（必须小写、不能以 _ 或 - 开头、不能含空格）"
        )
    return None


def check_settings(settings: object) -> CheckResult:
    """对启动期配置做一致性自检，返回 fatal / warnings 两类结论。"""
    fatal: list[str] = []
    warnings: list[str] = []

    chunk = getattr(settings, "chunk", None)
    if chunk is not None:
        max_chars = int(getattr(chunk, "recursive_max_chars", 0) or 0)
        overlap = int(getattr(chunk, "recursive_overlap_chars", 0) or 0)
        if max_chars <= 0:
            fatal.append("CHUNK_RECURSIVE_MAX_CHARS 必须为正数")
        if overlap >= max_chars > 0:
            fatal.append(
                "CHUNK_RECURSIVE_OVERLAP_CHARS 必须小于 CHUNK_RECURSIVE_MAX_CHARS"
                f"（当前 overlap={overlap} >= size={max_chars}，递归切分无法前进）"
            )
        sem_min = int(getattr(chunk, "semantic_min_chars", 0) or 0)
        sem_max = int(getattr(chunk, "semantic_max_chars", 0) or 0)
        if sem_min > sem_max:
            fatal.append(
                "CHUNK_SEMANTIC_MIN_CHARS 不能大于 CHUNK_SEMANTIC_MAX_CHARS"
                f"（当前 min={sem_min} > max={sem_max}）"
            )

    es = getattr(settings, "es", None)
    if es is not None:
        for env_name, attr in (
            ("ES_KEYWORD_INDEX_NAME", "keyword_index_name"),
            ("ES_NAVIGATION_INDEX_NAME", "navigation_index_name"),
            ("ES_ROUTE_INDEX_NAME", "route_index_name"),
        ):
            problem = _check_es_index_name(env_name, str(getattr(es, attr, "") or ""))
            if problem:
                fatal.append(problem)

    redis = getattr(settings, "redis", None)
    if redis is not None:
        ttl = int(getattr(redis, "lease_ttl_seconds", 0) or 0)
        renew = int(getattr(redis, "renew_interval_seconds", 0) or 0)
        if ttl <= 0:
            fatal.append("REDIS_LEASE_TTL_SECONDS 必须为正数")
        elif renew >= ttl:
            fatal.append(
                "REDIS_RENEW_INTERVAL_SECONDS 必须小于 REDIS_LEASE_TTL_SECONDS"
                f"（当前 renew={renew} >= ttl={ttl}，锁会在自己手里过期）"
            )

    memory = getattr(settings, "memory", None)
    if memory is not None:
        stuck_minutes = int(getattr(memory, "stuck_turn_timeout_minutes", 0) or 0)
        if stuck_minutes <= 0:
            fatal.append("MEMORY_STUCK_TURN_TIMEOUT_MINUTES 必须为正数")
        elif stuck_minutes * 60 <= _SSE_BUFFER_TTL_SECONDS:
            warnings.append(
                "MEMORY_STUCK_TURN_TIMEOUT_MINUTES 太小"
                f"（{stuck_minutes} 分钟 <= SSE 断线续传缓冲 {_SSE_BUFFER_TTL_SECONDS}s 秒），"
                "可能把正在续传的轮次误判为卡死"
            )

    rate_limit = getattr(settings, "rate_limit", None)
    if rate_limit is not None:
        for group in ("chat", "auth", "manage"):
            calls = int(getattr(rate_limit, f"{group}_calls", 0) or 0)
            window = int(getattr(rate_limit, f"{group}_window_seconds", 0) or 0)
            if calls <= 0 or window <= 0:
                warnings.append(
                    f"RATE_LIMIT_{group.upper()}_CALLS/WINDOW_SECONDS 非正数，该组限流实际不生效"
                    f"（calls={calls}, window={window}）"
                )

    for item in fatal:
        logger.error("settings self-check failed", problem=item)
    for item in warnings:
        logger.warning("settings self-check warning", problem=item)

    return CheckResult(fatal=tuple(fatal), warnings=tuple(warnings))
