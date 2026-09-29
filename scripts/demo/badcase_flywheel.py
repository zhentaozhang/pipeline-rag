#!/usr/bin/env python3
"""演示脚本：用固定的样例反馈演示"点踩 → 回归用例"的格式，不连数据库。

真正的线上回流入口是 app/api/manage_observability.py 的反馈接口 +
ChatExchangeFeedback 表；这里只演示 ingest_badcases() 的用例结构与去重逻辑，
输入来自模块内的 _DEMO_FEEDBACKS 常量（不是 MySQL/Redis 查询结果）。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any


class Colors:
    CYAN = "\033[96m"
    BLUE = "\033[94m"
    GREEN = "\033[92m"
    YELLOW = "\033[93m"
    RED = "\033[91m"
    BOLD = "\033[1m"
    DIM = "\033[2m"
    RESET = "\033[0m"


# 演示用样例反馈（写死的常量，不是线上数据）
_DEMO_FEEDBACKS = [
    {
        "feedback_id": "fb_202602_001",
        "conversation_id": "sess_chentang_8821",
        "question": "陈塘科创园的地下车位每月停车费是多少钱？",
        "model_output": "根据园区物业管理规定，陈塘园区地下停车位包月费用为 300 元/月。",
        "user_rating": -1,
        "user_correction": "回答有误！300元是地面固定车位，地下智能车库包月标准是 500 元/月，请更正！",
        "target_doc": "15_智慧园区公约与办公大楼物业管理指南.md",
        "category": "园区物业",
    },
    {
        "feedback_id": "fb_202602_002",
        "conversation_id": "sess_8090_1042",
        "question": "员工自考注册会计师（CPA）全科合格，集团能补贴多少钱？",
        "model_output": "集团鼓励员工考证，获得证书后可一次性报销考试报名费。",
        "user_rating": -1,
        "user_correction": "答漏了核心奖励！《在职进修考证补贴办法》明文规定，CPA属于A类国家级核心执业资格，全科通过一次性奖励 15000 元，且考务费100%全额实报实销。",
        "target_doc": "06_员工在职进修与专业资格考证补贴办法.md",
        "category": "人事福利",
    },
]


def ingest_badcases(feedbacks: list[dict[str, Any]], output_path: Path) -> dict[str, Any]:
    """处理用户负反馈，格式化为黄金回归测试用例集"""
    new_cases = []
    for item in feedbacks:
        case_entry = {
            "id": item["feedback_id"],
            "query": item["question"],
            "ground_truth": item["user_correction"],
            "target_document": item["target_doc"],
            "category": item["category"],
            "source": "online_user_thumbs_down",
            "added_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        new_cases.append(case_entry)

    existing_cases = []
    if output_path.exists():
        try:
            existing_cases = json.loads(output_path.read_text(encoding="utf-8"))
        except Exception:
            existing_cases = []

    # 按 query 去重合并
    seen_queries = {c["query"] for c in existing_cases}
    added_count = 0
    for nc in new_cases:
        if nc["query"] not in seen_queries:
            existing_cases.append(nc)
            added_count += 1

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(existing_cases, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    return {
        "total_cases": len(existing_cases),
        "new_added": added_count,
        "cases": existing_cases,
    }


def main():
    parser = argparse.ArgumentParser(description="鑫恩华用户反馈 Badcase 自动回流与回归工具")
    parser.add_argument(
        "--output",
        default="scripts/evaluation/datasets/badcase_regression_suite.json",
        help="输出回归测试集路径",
    )
    parser.add_argument(
        "--run-gate",
        action="store_true",
        help="入库后联动执行 gate_check.py（报告需为真实评测产出，否则门禁会判 FAIL）",
    )
    args = parser.parse_args()

    out_file = Path(args.output)

    print(
        f"\n{Colors.BOLD}{Colors.CYAN}╔════════════════════════════════════════════════════════════════════════════════════╗{Colors.RESET}"
    )
    print(
        f"{Colors.BOLD}{Colors.CYAN}║             鑫恩华集团 · 用户反馈点踩 (Badcase) 数据回流飞轮系统                     ║{Colors.RESET}"
    )
    print(
        f"{Colors.BOLD}{Colors.CYAN}╚════════════════════════════════════════════════════════════════════════════════════╝{Colors.RESET}\n"
    )

    print(f"{Colors.BOLD}[1. 点踩反馈样例（演示数据）]{Colors.RESET}")
    print(f"演示用样例反馈 {len(_DEMO_FEEDBACKS)} 条（常量，未查询线上库）：")
    for fb in _DEMO_FEEDBACKS:
        print(f'  • [{Colors.YELLOW}{fb["category"]}{Colors.RESET}] 问题: "{fb["question"]}"')
        print(f"    {Colors.DIM}原模型输出: {fb['model_output']}{Colors.RESET}")
        print(f"    {Colors.GREEN}用户校对标注: {fb['user_correction']}{Colors.RESET}")
        print(f"    目标规章: {fb['target_doc']}\n")

    print(f"{Colors.BOLD}[2. 结构化转化与测试集沉淀]{Colors.RESET}")
    res = ingest_badcases(_DEMO_FEEDBACKS, out_file)
    print(f"✓ 成功生成回归用例集: {Colors.CYAN}{out_file}{Colors.RESET}")
    print(
        f"  当前累计回流用例数: {Colors.BOLD}{res['total_cases']}{Colors.RESET} 条（本次新增: {res['new_added']} 条）\n"
    )

    if args.run_gate:
        print(f"{Colors.BOLD}[3. 触发自动化质量回归门禁 (Gate Check)]{Colors.RESET}")
        print("调用 scripts/evaluation/gate_check.py 验证既有模型在全集上的召回与忠实度指标...")
        import subprocess

        cmd = [
            sys.executable,
            "scripts/evaluation/gate_check.py",
        ]
        subprocess.run(cmd, check=True)

    print(f"\n{Colors.BOLD}{Colors.GREEN}演示流程结束：样例反馈已合并进回归集。{Colors.RESET}")


if __name__ == "__main__":
    main()
