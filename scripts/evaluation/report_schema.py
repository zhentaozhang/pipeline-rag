"""评测报告的统一口径。

历史问题：`recall_at_5_ids` 与 `recall_at_5`、`recall_at_5_parent_ids` 三套字段并存，
不同脚本各取一套，比较两份报告时经常拿错列。这里把"指标叫什么"收敛成一份映射，
报告里额外写一个 ``canonical`` 块，下游只认它。
"""

from __future__ import annotations

from typing import Any

# 规范名 → 报告里可能出现的字段（按优先级）。ids 口径是块级真值，优先。
CANONICAL_METRICS: dict[str, tuple[str, ...]] = {
    "recall@5": ("recall_at_5_ids", "recall_at_5"),
    "recall@final_k": ("recall_at_final_k_ids", "recall_at_final_k"),
    "mrr": ("mrr_ids", "mrr"),
    "ndcg@5": ("ndcg_at_5_ids", "ndcg_at_5"),
    "ndcg@final_k": ("ndcg_at_final_k_ids", "ndcg_at_final_k"),
}

CANONICAL_LATENCY: dict[str, str] = {
    "retrieval_p50_ms": "latency_retrieval_p50_ms",
    "retrieval_p95_ms": "latency_retrieval_p95_ms",
    "total_p50_ms": "latency_total_p50_ms",
    "total_p95_ms": "latency_total_p95_ms",
}


def _first_number(source: dict[str, Any], keys: tuple[str, ...]) -> float | None:
    for key in keys:
        value = source.get(key)
        if isinstance(value, (int, float)):
            return float(value)
    return None


def canonical_report(averages: dict[str, Any] | None) -> dict[str, Any]:
    """把一份 ``averages`` 归一成稳定的 canonical 块。"""
    source = averages or {}
    return {
        "metrics": {name: _first_number(source, keys) for name, keys in CANONICAL_METRICS.items()},
        "latency": {name: _first_number(source, (key,)) for name, key in CANONICAL_LATENCY.items()},
    }


def compare_canonical(
    base: dict[str, Any] | None, candidate: dict[str, Any] | None
) -> list[dict[str, Any]]:
    """逐指标给出 base → candidate 的差值与方向，缺任意一侧标记 insufficient。"""
    left = canonical_report(base)["metrics"]
    right = canonical_report(candidate)["metrics"]
    rows: list[dict[str, Any]] = []
    for name in CANONICAL_METRICS:
        before = left.get(name)
        after = right.get(name)
        if before is None or after is None:
            rows.append({"metric": name, "before": before, "after": after, "delta": None})
            continue
        delta = round(after - before, 6)
        rows.append(
            {
                "metric": name,
                "before": before,
                "after": after,
                "delta": delta,
                "direction": "up" if delta > 0 else ("down" if delta < 0 else "flat"),
            }
        )
    return rows
