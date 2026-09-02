"""把检索决策链归因到「gold 死在哪一步」。

输入是 `scripts/evaluation/runner.py` 产出的报告（需要新版：每条结果带
`gold_chunk_ids` 与 `decision_chain`）。输出按查询画像分桶的 gold 去向表：

    hit@5 / hit@final / dropped:<stage> / unrecalled

用法：
    python -m scripts.evaluation.analyze_decision_chain --report reports/xxx.json
"""

from __future__ import annotations

import argparse
import json
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

# gold 的最终去向。顺序即报告里的列顺序。
_STATUS_ORDER = (
    "hit@5",
    "hit@final",
    "dropped:accepted",
    "dropped:fused",
    "dropped:reranked",
    "dropped:reranked_filtered",
    "dropped:parent",
    "dropped:final",
    "unrecalled",
)


def _chain_map(records: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {str(rec.get("chunk_id")): rec for rec in records if rec.get("chunk_id")}


def classify_gold(gold_id: str, chain: dict[str, dict[str, Any]]) -> str:
    """返回 gold 的最终去向标签。"""
    record = chain.get(str(gold_id))
    if record is None:
        return "unrecalled"

    ranks = record.get("ranks") or {}
    final_rank = ranks.get("final")
    if final_rank is not None:
        return "hit@5" if int(final_rank) <= 5 else "hit@final"

    drop_stage = record.get("drop_stage")
    if not drop_stage:
        return "unrecalled"
    return f"dropped:{drop_stage}"


def analyze(report: dict[str, Any]) -> dict[str, Any]:
    """按 query profile 分桶统计 gold 去向。"""
    from app.rag.query_profile import build_query_profile

    buckets: dict[str, Counter[str]] = defaultdict(Counter)
    total_gold = 0
    questions_without_chain = 0

    for result in report.get("results", []) or []:
        gold_ids = [str(x) for x in (result.get("gold_chunk_ids") or [])]
        if not gold_ids:
            continue
        records = result.get("decision_chain") or []
        if not records:
            questions_without_chain += 1
            continue

        kind = build_query_profile(result.get("question") or "").kind
        chain = _chain_map(records)
        for gold_id in gold_ids:
            buckets[kind][classify_gold(gold_id, chain)] += 1
            total_gold += 1

    return {
        "total_gold": total_gold,
        "questions_without_chain": questions_without_chain,
        "buckets": {kind: dict(counter) for kind, counter in buckets.items()},
    }


def _format_table(summary: dict[str, Any]) -> str:
    buckets: dict[str, dict[str, int]] = summary["buckets"]
    if not buckets:
        return "没有可归因的 gold（报告缺少 gold_chunk_ids / decision_chain）。"

    kinds = sorted(buckets)
    columns = list(_STATUS_ORDER)
    header = ["kind", "gold"] + columns
    rows: list[list[str]] = [header]
    for kind in kinds:
        counts = buckets[kind]
        total = sum(counts.values())
        row = [kind, str(total)] + [str(counts.get(col, 0)) for col in columns]
        rows.append(row)

    widths = [max(len(row[i]) for row in rows) for i in range(len(header))]
    lines = ["  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)) for row in rows]

    drop_total: Counter[str] = Counter()
    for counts in buckets.values():
        for status, n in counts.items():
            if status.startswith("dropped:"):
                drop_total[status[len("dropped:") :]] += n
    if drop_total:
        lines.append("")
        lines.append("淘汰阶段分布：" + "，".join(f"{k}={v}" for k, v in drop_total.most_common()))
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="检索决策链归因")
    parser.add_argument("--report", required=True, help="runner 产出的报告 JSON")
    parser.add_argument("--json-out", default="", help="可选：把汇总写成 JSON")
    args = parser.parse_args(argv)

    path = Path(args.report)
    report = json.loads(path.read_text(encoding="utf-8"))
    summary = analyze(report)

    print(_format_table(summary))
    if summary["questions_without_chain"]:
        print(
            f"\n注意：{summary['questions_without_chain']} 条题有 gold 但没有 decision_chain，"
            "请用当前版本 runner 重新生成报告。"
        )

    if args.json_out:
        Path(args.json_out).write_text(
            json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(f"\n汇总已写入 {args.json_out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
