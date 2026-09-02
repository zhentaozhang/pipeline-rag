"""记忆侧基线探针：把「记忆到底提供了什么」量出来。

为什么需要它：长期摘要与事实记忆都默认开着/关着各一半，但两条路径都没有 golden set，
改动前无法判断是改好还是改坏。这里只量四件事，且都不依赖模型评判：
1) fact_recall——期望事实是否出现在注入文本里；
2) constraint_recall——期望约束（如「回答要简洁」）是否仍被带进前缀；
3) prompt_tokens——每轮记忆侧注入的 token（CJK 近似，见 app/common/tokens.py）；
4) load_latency_ms——记忆读取耗时，用于看 P95 是否被新逻辑拖慢。

用法：
    uv run python -m scripts.evaluation.memory_probe --cases reports/memory_cases.json
cases 文件格式见 load_cases()；conversation_id 必须是库里真实存在的会话。
"""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
from time import perf_counter
from typing import Any

import structlog

from app.common.tokens import estimate_cjk_tokens

logger = structlog.get_logger(__name__)


def percentile(values: list[float], q: float) -> float | None:
    """线性插值分位数（q ∈ [0, 1]）；空列表返回 None。"""
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return round(ordered[0], 2)
    pos = max(0.0, min(1.0, q)) * (len(ordered) - 1)
    lower = int(pos)
    upper = min(lower + 1, len(ordered) - 1)
    weight = pos - lower
    return round(ordered[lower] * (1 - weight) + ordered[upper] * weight, 2)


def _missing(text: str, expected: list[str]) -> list[str]:
    """返回期望项里没有出现在 text 中的那些（大小写不敏感）。"""
    haystack = text.lower()
    return [item for item in expected if item and item.lower() not in haystack]


def build_probe_row(
    case: dict[str, Any],
    *,
    prompt_text: str,
    latency_ms: float,
) -> dict[str, Any]:
    """构造一行探针结果。prompt_text 是记忆侧最终注入的文本。"""
    expect_facts = [str(x) for x in (case.get("expect_facts") or [])]
    expect_constraints = [str(x) for x in (case.get("expect_constraints") or [])]
    return {
        "id": str(case.get("id") or case.get("conversation_id") or ""),
        "conversation_id": str(case.get("conversation_id") or ""),
        "prompt_tokens": estimate_cjk_tokens(prompt_text),
        "prompt_chars": len(prompt_text),
        "load_latency_ms": round(latency_ms, 2),
        "expected_facts": expect_facts,
        "expected_constraints": expect_constraints,
        "missing_facts": _missing(prompt_text, expect_facts),
        "missing_constraints": _missing(prompt_text, expect_constraints),
    }


def summarize_probe(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """聚合探针结果（纯函数，便于单测）。"""
    if not rows:
        return {
            "cases": 0,
            "fact_recall": None,
            "constraint_recall": None,
            "prompt_tokens_avg": None,
            "prompt_tokens_p95": None,
            "load_latency_ms_p50": None,
            "load_latency_ms_p95": None,
        }
    total_facts = sum(len(r.get("expected_facts") or []) for r in rows)
    missing_facts = sum(len(r.get("missing_facts") or []) for r in rows)
    total_constraints = sum(len(r.get("expected_constraints") or []) for r in rows)
    missing_constraints = sum(len(r.get("missing_constraints") or []) for r in rows)
    tokens = [float(r.get("prompt_tokens") or 0) for r in rows]
    latencies = [float(r.get("load_latency_ms") or 0.0) for r in rows]
    return {
        "cases": len(rows),
        "fact_recall": round(1 - missing_facts / total_facts, 4) if total_facts else None,
        "constraint_recall": (
            round(1 - missing_constraints / total_constraints, 4) if total_constraints else None
        ),
        "prompt_tokens_avg": round(sum(tokens) / len(tokens), 2),
        "prompt_tokens_p95": percentile(tokens, 0.95),
        "load_latency_ms_p50": percentile(latencies, 0.5),
        "load_latency_ms_p95": percentile(latencies, 0.95),
    }


def load_cases(path: str) -> list[dict[str, Any]]:
    """读 cases 文件：{"cases": [{"id", "conversation_id", "expect_facts", "expect_constraints"}]}。"""
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    cases = data.get("cases") if isinstance(data, dict) else data
    if not isinstance(cases, list):
        raise ValueError('cases file must contain a list under the "cases" key')
    return [c for c in cases if isinstance(c, dict) and c.get("conversation_id")]


async def probe(cases: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """逐条量记忆注入文本与读取耗时。需要可用的 MySQL（会 init_db）。"""
    from app.chat.memory_service import PersistentConversationMemoryService
    from app.db.session import get_session_factory, init_db

    await init_db()
    factory = get_session_factory()
    if factory is None:
        raise RuntimeError("session factory not initialized")

    rows: list[dict[str, Any]] = []
    for case in cases:
        conversation_id = str(case["conversation_id"])
        async with factory() as db:
            started = perf_counter()
            try:
                context = await PersistentConversationMemoryService(db).load(conversation_id)
                prompt_text = context.to_prompt_text()
            except Exception as e:  # 单条会话失败不应中断整轮探针
                logger.warning("memory probe failed", conversation_id=conversation_id, error=str(e))
                prompt_text = ""
            latency_ms = (perf_counter() - started) * 1000
        rows.append(build_probe_row(case, prompt_text=prompt_text, latency_ms=latency_ms))
    return rows


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cases", required=True)
    parser.add_argument("--out", default="reports/memory_probe.json")
    parsed = parser.parse_args(argv)

    cases = load_cases(parsed.cases)
    rows = asyncio.run(probe(cases))
    summary = summarize_probe(rows)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    Path(parsed.out).parent.mkdir(parents=True, exist_ok=True)
    with open(parsed.out, "w", encoding="utf-8") as fh:
        json.dump({"summary": summary, "rows": rows}, fh, ensure_ascii=False, indent=2)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
