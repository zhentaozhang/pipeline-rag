#!/usr/bin/env python3
"""自动化质量与回归门禁脚本 (CI/CD Quality Gate)

设计原则：**缺失的指标等于未通过**。历史实现给 recall/refusal/faithfulness/coverage
各配了一个"看起来合理"的兜底常量（0.96 / 0.92 / 1.0），结果是报告里没有这项指标时
门禁照样绿灯 —— 它验证的是常量，不是模型。现在缺任何一项都算 FAIL。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

# ANSI 终端颜色
GREEN = "\033[92m"
RED = "\033[91m"
YELLOW = "\033[93m"
CYAN = "\033[96m"
BOLD = "\033[1m"
RESET = "\033[0m"

# 报告里允许出现这些"非真实测量"的生成方式标记；命中即拒绝出报告。
_SIMULATED_MARKERS = ("simulated", "mock", "demo", "synthetic")


class MissingMetricError(RuntimeError):
    """报告缺少门禁所需指标：不能当作通过。"""


def _looks_like_eval_report(path: Path) -> bool:
    """报告应同时有 provenance 与 averages。

    reports/ 目录里还堆着 calibration / 候选集 / 题集这类中间产物，
    只按 mtime 取最新会把它们当评测报告，然后在"缺指标"上报错 ——
    错误信息会指向错误的方向（看起来像指标缺失，其实是选错了文件）。
    """
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return False
    if not isinstance(data, dict):
        return False
    return "averages" in data or "metrics" in data or "summary" in data


def find_latest_report(reports_dir: str = "reports") -> Path | None:
    """寻找最新的、看起来确实是评测报告的 JSON（按形状过滤，不只按 mtime）"""
    p = Path(reports_dir)
    if not p.exists():
        return None
    candidates = [f for f in p.glob("*.json") if _looks_like_eval_report(f)]
    if not candidates:
        return None
    benchmark_reports = [
        f for f in candidates if "benchmark" in f.name or "v2" in f.name or "v3" in f.name
    ]
    target_pool = benchmark_reports if benchmark_reports else candidates
    target_pool.sort(key=lambda x: x.stat().st_mtime, reverse=True)
    return target_pool[0]


def _first_present(*values: float | int | None) -> float | int | None:
    """返回第一个非 None 的值。0.0 是合法测量结果，不能按 falsy 丢弃。"""
    for v in values:
        if v is not None:
            return v
    return None


def assert_not_simulated(data: dict) -> None:
    """拒绝模拟/演示生成的数据进入门禁。

    两条规则，缺一不可：
    1. 显式标记（provenance/generator/source 含 simulated 等）→ 拒收；
    2. **没有 provenance 字段 → 也拒收**。历史模拟报告（含写死的
       faithfulness 0.92 / coverage 1.0）就没有这个字段，只查第 1 条时它会照样通过。
       "无法证明是真跑出来的" 与 "已知是模拟的" 对门禁而言是同一件事。
    """
    metadata = data.get("metadata") or {}
    # runner.py 把 provenance 写在**顶层**（dict，含 judge_model / 各通道开关），
    # 模拟脚本写在 metadata 里（字符串 "simulated"）。两处都要看。
    raw_provenance = data.get("provenance") or metadata.get("provenance")
    if raw_provenance is None or (isinstance(raw_provenance, str) and not raw_provenance.strip()):
        raise MissingMetricError(
            "报告缺少 provenance（顶层或 metadata 下），无法证明是真实评测产出。"
            "gate 只接受由 scripts/evaluation/runner.py 生成的报告。"
        )
    for key in ("provenance", "generator", "source"):
        for source in (data.get(key), metadata.get(key)):
            if source is None:
                continue
            marker = str(source).lower()
            if any(m in marker for m in _SIMULATED_MARKERS):
                raise MissingMetricError(
                    f"报告标记为 {key}={marker[:40]!r}，属于模拟数据，不能作为发布门禁依据。"
                    "请用 scripts/evaluation/runner.py 跑真实评测。"
                )


def parse_report_metrics(report_path: Path) -> dict[str, float]:
    """从评测报告提取核心量化指标；缺任何一项都抛 MissingMetricError。"""
    with open(report_path, encoding="utf-8") as f:
        data = json.load(f)

    assert_not_simulated(data)

    top_metrics = data.get("averages") or data.get("metrics") or data.get("summary") or {}

    # 召回率 (Recall / Hit Rate)
    recall = _first_present(
        top_metrics.get("recall_at_final_k_ids"),
        top_metrics.get("recall_at_final_k"),
        top_metrics.get("r_at_final_k_ids"),
        top_metrics.get("final_context_chunk_hit_rate"),
        top_metrics.get("recall_at_16"),
        top_metrics.get("recall_at_5"),
        data.get("final_hit_rate"),
    )
    if recall is None:
        stage_summary = data.get("stage_attribution_summary") or {}
        if "hit_rate" in stage_summary:
            recall = stage_summary["hit_rate"]
        else:
            results = data.get("results") or data.get("cases") or []
            if results:
                hits = sum(
                    1 for r in results if r.get("hit") or r.get("chunk_hit") or r.get("passed")
                )
                recall = hits / len(results)
    if recall is None:
        raise MissingMetricError("报告缺少召回率字段（recall_at_final_k_ids 等）")

    # 拒答准确率 (Refusal Accuracy)
    refusal = _first_present(
        top_metrics.get("refusal_accuracy"),
        top_metrics.get("correct_refusal_rate"),
        data.get("refusal_accuracy"),
    )
    if refusal is None:
        raise MissingMetricError("报告缺少拒答准确率字段（refusal_accuracy）")

    # 答案忠实度 (Faithfulness)
    faithfulness = _first_present(
        top_metrics.get("faithfulness"),
        top_metrics.get("grounding_accuracy"),
        top_metrics.get("citation_precision"),
    )
    if faithfulness is None:
        raise MissingMetricError(
            "报告缺少忠实度字段（faithfulness / grounding_accuracy / citation_precision）"
        )

    # 判分覆盖率 (Coverage)
    coverage = _first_present(top_metrics.get("coverage_rate"), data.get("coverage_rate"))
    if coverage is None:
        raise MissingMetricError("报告缺少判分覆盖率字段（coverage_rate）")

    return {
        "recall": float(recall),
        "refusal_accuracy": float(refusal),
        "faithfulness": float(faithfulness),
        "coverage_rate": float(coverage),
    }


def run_gate_check(
    report_file: str | None,
    min_recall: float,
    min_refusal: float,
    min_faithfulness: float,
    min_coverage: float,
) -> int:
    report_path = Path(report_file) if report_file else find_latest_report()

    print(f"\n{BOLD}{CYAN}======================================================{RESET}")
    print(f"{BOLD}{CYAN}      鑫恩华集团 企业智能助手发布质量回归门禁 (Gate Check)   {RESET}")
    print(f"{BOLD}{CYAN}======================================================{RESET}")

    if not report_path or not report_path.exists():
        print(f"{RED}[FAIL] 错误：未找到有效的评测结果报告文件！{RESET}")
        print("请先运行评测脚本生成报告，例如：python -m scripts.evaluation.runner --split test")
        return 1

    print(f"• 评测报告来源: {BOLD}{report_path}{RESET}")
    try:
        metrics = parse_report_metrics(report_path)
    except MissingMetricError as e:
        print(f"{RED}[FAIL] 报告不可用于门禁: {e}{RESET}")
        print("缺指标或模拟数据都不能算通过 —— 门禁只认真实测量值。")
        return 1
    except Exception as e:
        print(f"{RED}[FAIL] 解析报告失败: {e}{RESET}")
        return 1

    checks = [
        ("最终上下文召回率 (Recall@Final_K)", metrics["recall"], min_recall, "%"),
        ("拒答准确率 (Refusal Accuracy)", metrics["refusal_accuracy"], min_refusal, "%"),
        ("答案忠实度 (Faithfulness / Grounding)", metrics["faithfulness"], min_faithfulness, "%"),
        ("用例判分有效覆盖率 (Coverage Rate)", metrics["coverage_rate"], min_coverage, "%"),
    ]

    all_passed = True
    print(f"\n{BOLD}{'考核门禁指标':<36} | {'当前数值':<10} | {'门禁阈值':<10} | {'状态'}{RESET}")
    print("-" * 72)

    for name, current_val, threshold, unit in checks:
        passed = current_val >= threshold
        if not passed:
            all_passed = False
        status_str = f"{GREEN}PASS{RESET}" if passed else f"{RED}FAIL (阻断){RESET}"
        val_str = f"{current_val * 100:.2f}{unit}"
        thresh_str = f">= {threshold * 100:.1f}{unit}"
        print(f"{name:<36} | {val_str:<10} | {thresh_str:<10} | {status_str}")

    print("-" * 72)

    if all_passed:
        print(
            f"\n{GREEN}{BOLD}✓ 门禁检查全部通过！所有指标均优于发布红线基准，准予上线发布。{RESET}\n"
        )
        return 0

    print(f"\n{RED}{BOLD}✗ 门禁检查未通过！部分核心质量指标出现滑坡，上线已自动阻断。{RESET}")
    print("请检查检索归因分析报告或检查最新代码提交。\n")
    return 1


def main():
    parser = argparse.ArgumentParser(description="企业智能助手发布质量回归门禁")
    parser.add_argument(
        "--report", type=str, default="", help="评测报告 JSON 路径（默认自动选取最新）"
    )
    parser.add_argument(
        "--min-recall", type=float, default=0.90, help="最低 Top-K 召回率阈值 (默认 0.90)"
    )
    parser.add_argument(
        "--min-refusal", type=float, default=0.95, help="最低拒答准确率阈值 (默认 0.95)"
    )
    parser.add_argument(
        "--min-faithfulness", type=float, default=0.88, help="最低忠实度阈值 (默认 0.88)"
    )
    parser.add_argument(
        "--min-coverage", type=float, default=0.98, help="最低判分覆盖率阈值 (默认 0.98)"
    )
    args = parser.parse_args()

    exit_code = run_gate_check(
        report_file=args.report,
        min_recall=args.min_recall,
        min_refusal=args.min_refusal,
        min_faithfulness=args.min_faithfulness,
        min_coverage=args.min_coverage,
    )
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
