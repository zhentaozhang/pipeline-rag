"""Real Prometheus metrics — re-exports overlapping metrics from tracer.py."""

from __future__ import annotations

from prometheus_client import Counter as _Counter
from prometheus_client import Gauge as _Gauge
from prometheus_client import Histogram as _Histogram

from app.observability.metric_defs import (
    LLM_CACHE_HIT_TOKEN_TOTAL,
    LLM_CACHE_MISS_TOKEN_TOTAL,
    LLM_CALL_DURATION_SECONDS,
    LLM_CALL_TOTAL,
    LLM_COST_TOTAL,
    LLM_TOKEN_TOTAL,
    RETRIEVAL_CHANNEL_DURATION,
    RETRIEVAL_CHANNEL_TOTAL,
    RETRIEVAL_EMPTY_TOTAL,
)

# 指标定义分布在两处：通用 LLM/检索/评估指标在 app/observability/metric_defs.py，
# 业务域指标（对话、文档、记忆、降级）在本模块。业务代码统一从本模块导入，所以把
# metric_defs 的名字在这里再导出一次；__all__ 同时承担"这是再导出"的声明，避免 ruff
# 把再导出当作未使用 import。
__all__ = [
    "ACTIVE_EXCHANGES",
    "AGGREGATOR_PARTIAL_TOTAL",
    "CONTEXT_TRUNCATION_TOTAL",
    "CONTEXT_WINDOW_UTILIZATION",
    "DEGRADATION_TOTAL",
    "DOCUMENT_RECONCILE_DOCUMENTS",
    "DOCUMENT_RECONCILE_GAP_TOTAL",
    "ES_BULK_FAILED_TOTAL",
    "EXCHANGE_RATING_TOTAL",
    "EXCHANGE_TOTAL",
    "EXECUTION_MODE_TOTAL",
    "FACT_MEMORY_WRITE_TOTAL",
    "MEMORY_INJECT_TOKENS",
    "LLM_CACHE_HIT_TOKEN_TOTAL",
    "LLM_CACHE_MISS_TOKEN_TOTAL",
    "LLM_CALL_DURATION_SECONDS",
    "LLM_CALL_TOTAL",
    "LLM_COST_TOTAL",
    "LLM_FINISH_REASON_TOTAL",
    "LLM_TOKEN_TOTAL",
    "MEMORY_BACKLOG_TURNS",
    "MEMORY_COMPACTION_TRIGGER_TOTAL",
    "PROFILE_FAILURE_TOTAL",
    "RERANK_TOTAL",
    "RETRIEVAL_CHANNEL_DURATION",
    "RETRIEVAL_CHANNEL_TOTAL",
    "RETRIEVAL_EMPTY_TOTAL",
]

# Chat subsystem
EXCHANGE_TOTAL = _Counter("exchange_total", "对话完成总数")
EXCHANGE_RATING_TOTAL = _Counter("exchange_rating_total", "对话评分总数", ["rating"])
EXECUTION_MODE_TOTAL = _Counter("execution_mode_total", "执行模式分布", ["mode"])
ACTIVE_EXCHANGES = _Gauge("active_exchanges", "当前活跃对话数")

# LLM subsystem
LLM_FINISH_REASON_TOTAL = _Counter(
    "llm_finish_reason_total", "LLM 结束原因分布", ["model", "reason"]
)

# Context subsystem
CONTEXT_WINDOW_UTILIZATION = _Gauge("context_window_utilization", "上下文窗口利用率")
CONTEXT_TRUNCATION_TOTAL = _Counter("context_truncation_total", "上下文截断次数", ["reason"])

# Document pipeline subsystem（B0-2/B0-3）：入湖写入的部分失败必须可见
# ES bulk 是按 _id 幂等写入，失败条数 > 0 时上层要重试补齐，所以按「条数」而不是「次数」计数
ES_BULK_FAILED_TOTAL = _Counter(
    "es_bulk_failed_total",
    "ES bulk 批量写入失败条数（按流水线阶段）",
    ["stage"],
)
# profile 是流水线终点后的「增强」步骤：失败只记指标，不改写文档已成功语义
PROFILE_FAILURE_TOTAL = _Counter(
    "profile_failure_total",
    "文档画像生成失败次数（不改写文档 parse/index 状态）",
)

# Rerank subsystem（B2-4）：重排是我方默认开启的链路，失败必须能算失败率
RERANK_TOTAL = _Counter(
    "rerank_total",
    "重排调用结果（ok/skipped/unavailable）",
    ["outcome"],
)
# 多 Worker 综合（B2-2）：有 Worker 失败/空返回时，综合回答会缺维度
AGGREGATOR_PARTIAL_TOTAL = _Counter(
    "aggregator_partial_total",
    "综合回答时存在失败或空返回 Worker 的次数",
)

# Reconcile subsystem（B4-6）：对账差距必须能被运维看见，否则"只报告不删除"等于没报告
DOCUMENT_RECONCILE_GAP_TOTAL = _Counter(
    "document_reconcile_gap_total",
    "对账发现的缺失/残留条数（只报告，不自动删除）",
    ["store", "kind"],
)
DOCUMENT_RECONCILE_DOCUMENTS = _Gauge(
    "document_reconcile_documents",
    "对账扫描到的文档/对象数",
    ["store"],
)

# Memory subsystem（P1-mem）：摘要滞后必须可见——积压轮数 = 滑出窗口且尚未摘要的轮次，
# 这部分对话既不在最近窗口里也不在摘要里，是真实的信息缺口。
MEMORY_BACKLOG_TURNS = _Histogram(
    "memory_backlog_turns",
    "滑出窗口且尚未被摘要的已完成轮次数",
    buckets=(0, 1, 2, 3, 5, 8, 13, 21),
)
MEMORY_INJECT_TOKENS = _Histogram(
    "memory_inject_tokens",
    "单轮记忆注入的估算 token 数（顺序值受 inject_max_tokens 约束）",
    buckets=(0, 32, 64, 128, 256, 400, 800),
)
# 写入结果按 outcome 三分：inserted / superseded / duplicates
FACT_MEMORY_WRITE_TOTAL = _Counter(
    "fact_memory_write_total",
    "事实记忆写入结果（inserted/superseded/duplicates）",
    ["outcome"],
)

MEMORY_COMPACTION_TRIGGER_TOTAL = _Counter(
    "memory_compression_trigger_total",
    "记忆压缩（compaction）触发决策（dispatched/deferred）；指标名沿用旧值避免看板断档",
    ["decision"],
)

# Degradation subsystem（体检 C5）：功能降级统一观测
DEGRADATION_TOTAL = _Counter(
    "degradation_total",
    "功能降级次数（静默降级可见化）",
    ["reason"],
)
