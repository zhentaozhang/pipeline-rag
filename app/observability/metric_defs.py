"""Prometheus 指标定义（纯声明，不依赖任何业务模块）。

新增指标加在这里；tracer.py 仍 re-export 这些名字，历史导入路径不会失效。拆出原因见
docs/engineering-notes.md「app/observability/metric_defs.py」。"""

from __future__ import annotations

from prometheus_client import Counter, Gauge, Histogram

# ── Stage（管道阶段） ────────────────────────────────────────────

STAGE_DURATION_SECONDS = Histogram(
    "stage_duration_seconds",
    "Stage duration in seconds",
    ["kind", "name", "status"],
)
STAGE_CALL_TOTAL = Counter(
    "stage_call_total",
    "Stage call count",
    ["kind", "name", "status"],
)

LLM_CALL_TOTAL = Counter(
    "llm_call_total",
    "LLM call count",
    ["model", "status"],
)
LLM_TOKEN_TOTAL = Counter(
    "llm_token_total",
    "LLM token count",
    ["model", "token_type"],
)
LLM_CALL_DURATION_SECONDS = Histogram(
    "llm_call_duration_seconds",
    "LLM call duration in seconds",
    ["model"],
)
LLM_COST_TOTAL = Counter(
    "llm_cost_total",
    "LLM cost total (USD)",
    ["model"],
)

# Prompt Caching（P0）：缓存命中/未命中 input token，命中率 = hit/(hit+miss)
LLM_CACHE_HIT_TOKEN_TOTAL = Counter(
    "llm_cache_hit_token_total",
    "LLM prompt tokens served from context cache",
    ["model"],
)
LLM_CACHE_MISS_TOKEN_TOTAL = Counter(
    "llm_cache_miss_token_total",
    "LLM prompt tokens not served from context cache",
    ["model"],
)

RETRIEVAL_EMPTY_TOTAL = Counter(
    "retrieval_empty_total",
    "Empty retrieval count",
    ["reason"],
)
RETRIEVAL_CHANNEL_TOTAL = Counter(
    "retrieval_channel_total",
    "Retrieval channel count",
    ["channel", "state"],
)

RETRIEVAL_CHANNEL_DURATION = Histogram(
    "retrieval_channel_duration_seconds",
    "Retrieval channel duration in seconds",
    ["channel"],
)

EVALUATION_SCORE = Gauge(
    "evaluation_score",
    "Evaluation metric score",
    ["metric_name"],
)

EVALUATION_SCORE_HISTOGRAM = Histogram(
    "evaluation_score_bucket",
    "Evaluation score distribution",
    ["metric_name"],
    buckets=(0.0, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 1.0),
)
