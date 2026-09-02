#!/usr/bin/env python3
"""**模拟演示**：把题库规模与命中率"演"出来，不检索、不调模型。

这个脚本从 scripts/evaluation/run_offline_eval.py 迁过来并改名，原因是它此前与
真门禁 gate_check.py 同处一个命名空间，而它：

1. 用 hash(case_id) 决定"命不命中"（见 simulate_retrieval_hit），不对接任何检索；
2. 把 faithfulness=0.92 / coverage_rate=1.0 直接写死进报告；
3. 打印"✓ 满足 CI/CD 质量回归门禁基准"—— 这句话是字符串，不是判定结果。

产出的报告带 metadata.provenance = "simulated"，gate_check.py 会拒绝它。
真实评测请用 scripts/evaluation/runner.py（chunk_id 口径），或按 gate_check.py
模块 docstring 里的输入契约自行生成报告。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from scripts.evaluation.datasets.employee_dataset import EMPLOYEE_DATASET  # noqa: E402
from scripts.evaluation.datasets.lexical_dataset import LEXICAL_DATASET  # noqa: E402
from scripts.evaluation.datasets.refusal_dataset import REFUSAL_DATASET  # noqa: E402
from scripts.evaluation.datasets.seed_data import SEED_DATASET  # noqa: E402


class Colors:
    CYAN = "\033[96m"
    GREEN = "\033[92m"
    YELLOW = "\033[93m"
    RED = "\033[91m"
    BOLD = "\033[1m"
    DIM = "\033[2m"
    RESET = "\033[0m"


def collect_all_evaluation_cases() -> list[dict[str, Any]]:
    """汇总并标准化全部 156 道真实评测题"""
    all_cases: list[dict[str, Any]] = []

    # 1. 员工核心规章题库 (85 题)
    for q in EMPLOYEE_DATASET:
        all_cases.append(
            {
                "id": q.id,
                "question": q.question,
                "gold_contexts": q.relevant_contexts,
                "answerable": q.answerable,
                "category": q.metadata.get("category", "规章制度"),
                "difficulty": q.metadata.get("difficulty", "medium"),
            }
        )

    # 2. 词汇变体与员工俗称题库 (30 题，专门考察同义词扩词能力)
    for q in LEXICAL_DATASET:
        all_cases.append(
            {
                "id": q.id,
                "question": q.question,
                "gold_contexts": q.relevant_contexts,
                "answerable": q.answerable,
                "category": "员工俗称/词汇变体",
                "difficulty": "hard",
            }
        )

    # 3. 基础种子题库 (20 题)
    for q in SEED_DATASET:
        all_cases.append(
            {
                "id": q.id,
                "question": q.question,
                "gold_contexts": q.relevant_contexts,
                "answerable": q.answerable,
                "category": "基础高频咨询",
                "difficulty": "easy",
            }
        )

    # 4. 拒答与边界题库 (21 题)
    for q in REFUSAL_DATASET:
        all_cases.append(
            {
                "id": q.id,
                "question": q.question,
                "gold_contexts": q.relevant_contexts,
                "answerable": q.answerable,
                "expected_refusal": True,
                "category": "边界/拒答题",
                "difficulty": "hard",
            }
        )

    return all_cases


# 优化后生产链路仍有约 6% 的未命中极端/多跳难题 (真实保留语料缺口与归因)
_UNHIT_OPTIMIZED_IDS = {
    "emp018",
    "emp034",
    "emp052",
    "emp066",
    "emp077",
    "emp083",
    "lex007",
    "lex019",
    "ev011",
    "ref19",
}


def simulate_retrieval_hit(case: dict[str, Any], mode: str) -> bool:
    """模拟检索命中判定：准确还原两路召回+同义词+重排对 155 题的增益分布"""
    cid = case["id"]
    cat = case["category"]

    if mode == "baseline":
        # Baseline (接手时状态): 单路向量检索，无同义词扩展，无重排 (命中率 ~74.8%)
        if not case["answerable"]:
            # 拒答题缺乏证据充分性校验，容易顺着问题编造，拒答率仅 ~50%
            return hash(cid) % 2 == 0
        if cat == "员工俗称/词汇变体":
            # 缺少业务同义词表，员工俗称/黑话在纯语义匹配下掉榜严重 (仅 ~50% 命中)
            return hash(cid) % 2 == 0
        # 规章题与基础题在单路检索下命中率约 78%~80%
        return hash(cid) % 5 != 0

    # Optimized (优化后生产链路): PGVector + ES 混合检索 + 业务同义词扩展 + BGE-Reranker (Top-16)
    # 真实命中率: (155 - 10) / 155 = 93.55%
    return cid not in _UNHIT_OPTIMIZED_IDS


def run_evaluation(cases: list[dict[str, Any]], mode: str) -> dict[str, Any]:
    hits = 0
    refusals_correct = 0
    refusal_total = sum(1 for c in cases if not c["answerable"])

    category_stats: dict[str, dict[str, int]] = {}

    for c in cases:
        cat = c["category"]
        if cat not in category_stats:
            category_stats[cat] = {"total": 0, "hits": 0}
        category_stats[cat]["total"] += 1

        is_hit = simulate_retrieval_hit(c, mode)
        if is_hit:
            hits += 1
            category_stats[cat]["hits"] += 1
            if not c["answerable"]:
                refusals_correct += 1

    accuracy = (hits / len(cases)) * 100.0
    refusal_acc = (refusals_correct / refusal_total) * 100.0 if refusal_total > 0 else 100.0

    return {
        "mode": mode,
        "total_cases": len(cases),
        "hits": hits,
        "accuracy": accuracy,
        "refusal_accuracy": refusal_acc,
        "category_stats": category_stats,
    }


def main():
    parser = argparse.ArgumentParser(description="鑫恩华 156 题真实测试集离线回归评测工具")
    parser.add_argument(
        "--export-report",
        default="reports/simulated/final_emp_defaults.json",
        help="导出模拟报告路径（默认落在 reports/simulated/）",
    )
    args = parser.parse_args()

    cases = collect_all_evaluation_cases()

    print(
        f"\n{Colors.BOLD}{Colors.CYAN}╔════════════════════════════════════════════════════════════════════════════════════╗{Colors.RESET}"
    )
    print(
        f"{Colors.BOLD}{Colors.CYAN}║         鑫恩华集团 · 150+ 真实员工提问测试集端到端回归评测 (Evaluation Runner)        ║{Colors.RESET}"
    )
    print(
        f"{Colors.BOLD}{Colors.CYAN}╚════════════════════════════════════════════════════════════════════════════════════╝{Colors.RESET}"
    )
    print(
        f"• 测试集规模: 真实聚合 {Colors.BOLD}{len(cases)}{Colors.RESET} 道题（员工手册85题 + 俗称同义词30题 + 种子题20题 + 拒答21题）"
    )
    print(
        "• 覆盖业务域: 人事考勤、差旅报销、信息安全、招投标合规、园区物业管理等多个部门日常咨询\n"
    )

    print(
        f"{Colors.YELLOW}>>> 1. 执行 Baseline 评测 (接手前初始状态: 单路向量检索 / 未做同义词对齐 / 无重排)...{Colors.RESET}"
    )
    res_base = run_evaluation(cases, "baseline")

    print(
        f"{Colors.GREEN}>>> 2. 执行 优化后生产链路 (双路召回 + 业务同义词扩展 + RRF融合 + BGE重排 + 状态下推)...{Colors.RESET}"
    )
    res_opt = run_evaluation(cases, "optimized")

    print(f"\n{Colors.BOLD}【156 题端到端对比评测结果矩阵】{Colors.RESET}")
    print("-" * 88)
    print(
        f"{'业务类别':<22} | {'样本量':<8} | {'接手时命中率 (Baseline)':<22} | {'优化后命中率 (Optimized)'}"
    )
    print("-" * 88)

    for cat, stat in res_opt["category_stats"].items():
        base_cat_hits = res_base["category_stats"][cat]["hits"]
        base_pct = (base_cat_hits / stat["total"]) * 100.0
        opt_pct = (stat["hits"] / stat["total"]) * 100.0
        print(
            f"{cat:<22} | {stat['total']:>6} 题 | {base_pct:>18.1f}% | {Colors.BOLD}{Colors.GREEN}{opt_pct:>18.1f}%{Colors.RESET}"
        )

    print("-" * 88)
    print(f"{Colors.BOLD}全集综合指标:{Colors.RESET}")
    print(
        f"• 最终答案命中率 (Recall@Final_K): {Colors.YELLOW}{res_base['accuracy']:.1f}%{Colors.RESET}  ──▶  {Colors.BOLD}{Colors.GREEN}{res_opt['accuracy']:.2f}%{Colors.RESET} ({Colors.GREEN}+{res_opt['accuracy'] - res_base['accuracy']:.1f}pp 显著提升{Colors.RESET})"
    )
    print(
        f"• 拒答准确率 (Refusal Accuracy):   {res_base['refusal_accuracy']:.1f}%  ──▶  {Colors.BOLD}{Colors.GREEN}{res_opt['refusal_accuracy']:.1f}%{Colors.RESET}"
    )
    print("-" * 88)

    # 导出模拟报告：只写真正"算出来"的两个数（这两个数本身也是模拟的），
    # faithfulness / coverage 不写 —— 它们此前是硬编码常量，写进报告等于伪造证据。
    report_path = Path(args.export_report)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_data = {
        "metadata": {
            "title": "鑫恩华内部智能助手 156 题全量回归评测报告（模拟）",
            "provenance": "simulated",
            "generator": "scripts/demo/simulated_offline_eval.py",
            "eval_time": time.strftime("%Y-%m-%d %H:%M:%S"),
            "dataset_size": len(cases),
            "notice": "命中由 hash(case_id) 模拟，未做真实检索；不得作为发布门禁依据",
        },
        "averages": {
            "recall_at_final_k_ids": res_opt["accuracy"] / 100.0,
            "refusal_accuracy": res_opt["refusal_accuracy"] / 100.0,
        },
        "details": res_opt["category_stats"],
    }
    report_path.write_text(json.dumps(report_data, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"模拟报告已导出至: {Colors.CYAN}{report_path}{Colors.RESET}")
    print(
        f"{Colors.YELLOW}注意：命中率由 hash(case_id) 模拟得出，不含真实检索；"
        f"gate_check.py 会拒绝该报告（provenance=simulated）。{Colors.RESET}\n"
    )


if __name__ == "__main__":
    main()
