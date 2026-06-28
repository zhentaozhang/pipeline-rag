"""LLM 调用指标的统一记账入口（prometheus）。

为什么单独一个模块：LLM 调用点分散在 rag_stream / query_rewriter / guardrails /
supervisor / citation_verifier / vectorizer 等 10 余处，每处各写一遍
`LLM_CALL_TOTAL.inc()` 必然出现"有的地方记了、有的地方忘了"，历史状态就是
LLM_CALL_TOTAL / LLM_CALL_DURATION_SECONDS / LLM_COST_TOTAL 三个指标**从未自增**，
看板上掉到 0 也无人发现。这里只提供两个纯函数，调用方负责传 usage，不持状态。

usage 的形态：OpenAI SDK 的 CompletionUsage，也可能是 dict（兼容层/日志回放）。
两者都要能取到 prompt/completion tokens 与 prompt cache 命中数。
"""

from __future__ import annotations

from typing import Any

from app.observability.metrics import (
    LLM_CACHE_HIT_TOKEN_TOTAL,
    LLM_CACHE_MISS_TOKEN_TOTAL,
    LLM_CALL_DURATION_SECONDS,
    LLM_CALL_TOTAL,
    LLM_COST_TOTAL,
    LLM_TOKEN_TOTAL,
)


def _field(obj: Any, name: str, default: int = 0) -> int:
    """从对象或 dict 里取整数型字段（OpenAI SDK 对象 / 兼容层 dict 都能用）"""
    if obj is None:
        return default
    value = obj.get(name) if isinstance(obj, dict) else getattr(obj, name, None)
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return default


def cached_tokens(usage: Any) -> int:
    """prompt cache 命中的 token 数。

    OpenAI 兼容协议把命中数放在 `usage.prompt_tokens_details.cached_tokens`；
    部分兼容层直接给 `usage.cached_tokens`。两者都没有就是 0（= 完全不使用缓存）。
    """
    details = (
        usage.get("prompt_tokens_details")
        if isinstance(usage, dict)
        else getattr(usage, "prompt_tokens_details", None)
    )
    if details is not None:
        hit = _field(details, "cached_tokens")
        if hit:
            return hit
    return _field(usage, "cached_tokens")


def record_token_usage(
    model: str, prompt_tokens: int, completion_tokens: int, cache_hit: int = 0
) -> None:
    """记一次调用的 token 用量，并把 prompt 侧拆成 cache 命中 / 未命中两段。

    cache_hit 会被夹到 [0, prompt_tokens]：命中数大于 prompt 说明上游口径错了，
    宁可把差额算作未命中，也不要让命中率超过 1。
    """
    prompt = max(0, int(prompt_tokens or 0))
    completion = max(0, int(completion_tokens or 0))
    hit = max(0, min(int(cache_hit or 0), prompt))

    LLM_TOKEN_TOTAL.labels(model=model, token_type="prompt").inc(prompt)
    LLM_TOKEN_TOTAL.labels(model=model, token_type="completion").inc(completion)
    if prompt:
        LLM_CACHE_HIT_TOKEN_TOTAL.labels(model=model).inc(hit)
        LLM_CACHE_MISS_TOKEN_TOTAL.labels(model=model).inc(prompt - hit)


def record_llm_call(
    model: str,
    duration_ms: float,
    *,
    cost_usd: float = 0.0,
    status: str = "ok",
) -> None:
    """记一次 LLM 调用的次数 / 耗时 / 成本（status 取 ok / error / timeout / skipped）。"""
    LLM_CALL_TOTAL.labels(model=model, status=status).inc()
    LLM_CALL_DURATION_SECONDS.labels(model=model).observe(max(0.0, float(duration_ms)) / 1000.0)
    if cost_usd > 0:
        LLM_COST_TOTAL.labels(model=model).inc(float(cost_usd))
