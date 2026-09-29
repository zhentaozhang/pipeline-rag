#!/usr/bin/env python3
"""
scripts/policy_conflict_detector.py

鑫恩华集团 · 制度版本冲突与条款歧义检测器 (Policy Conflict Detector)

业务痛点：
企业在制度迭代时（如发布 2026 版差旅制度），由于文档体量庞大，新老制度在同一维度（如上海住宿报销上限、
私车油补、审批时限、餐饮补贴）存在数值或条件冲突。若未在入库前检测并废除旧规，将导致 RAG 检索同时召回
两套互相矛盾的条款，造成模型“幻觉”或答案串规。

功能：
1. 提取两份或多份制度文档的关键数字条款与实体规则（住宿、餐补、里程、时效、审批人）。
2. 执行跨版本规则比对矩阵，输出冲突报警（CRITICAL / WARNING / NOTICE）。
3. 给出治理操作建议：自动调用 DocumentGovernanceService 将旧版制度标记为 deprecated 并驱逐缓存。
"""

from __future__ import annotations

import argparse
import json
import re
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


# ==========================================
# 条款规则抽取规则集
# ==========================================
CLAUSE_PATTERNS = [
    {
        "dimension": "一线/A类城市经理级住宿上限",
        "pattern": r"(?:经理级.*?([0-9]{3,4})\s*元/晚|部门经理.*?([0-9]{3,4})\s*元\s*/\s*间夜)",
        "unit": "元/间夜",
    },
    {
        "dimension": "一线/A类城市普通员工住宿上限",
        "pattern": r"(?:员工级.*?([0-9]{3,4})\s*元/晚|普通员工.*?([0-9]{3,4})\s*元\s*/\s*间夜)",
        "unit": "元/间夜",
    },
    {
        "dimension": "私车公用自驾综合补贴",
        "pattern": r"(?:自驾报销标准[：:]\s*([0-9]+(?:\.[0-9]+)?)\s*元/公里|基准为人民币\s*([0-9]+(?:\.[0-9]+)?)\s*元\s*/\s*公里)",
        "unit": "元/公里",
    },
    {
        "dimension": "出差餐饮补助包干标准",
        "pattern": r"(?:A类城市\s*\|\s*([0-9]{2,3})\s*元/天|历史包干标准为人民币\s*([0-9]{2,3})\s*元\s*/\s*人\s*/\s*天)",
        "unit": "元/天",
    },
    {
        "dimension": "差旅报销申请提报时限",
        "pattern": r"(?:差旅结束后的\s*([0-9]{1,2})\s*个工作日内|回司后\s*([0-9]{1,2})\s*个自然日内)",
        "unit": "天",
    },
]


def extract_policy_clauses(file_path: Path) -> dict[str, Any]:
    """从制度文档中抽取关键数值与规则条款"""
    if not file_path.exists():
        raise FileNotFoundError(f"文件不存在: {file_path}")

    raw_content = file_path.read_text(encoding="utf-8")
    # 消除 Markdown 加粗等干扰字符，保证数字正则稳定抽取
    clean_content = raw_content.replace("**", "").replace("`", "")
    extracted = {}

    for rule in CLAUSE_PATTERNS:
        dim = rule["dimension"]
        mat = re.search(rule["pattern"], clean_content, re.IGNORECASE)
        if mat:
            # 获取第一个非空的分组匹配值
            matched_val = next(g for g in mat.groups() if g is not None)
            extracted[dim] = {
                "raw_match": mat.group(0).strip(),
                "value": matched_val,
                "unit": rule["unit"],
            }
        else:
            extracted[dim] = None

    return {
        "file_name": file_path.name,
        "path": str(file_path),
        "char_count": len(raw_content),
        "clauses": extracted,
    }


def compare_policy_versions(
    new_doc: dict[str, Any], old_doc: dict[str, Any]
) -> list[dict[str, Any]]:
    """比对新旧版本条款，识别冲突与重大变更"""
    conflicts = []

    for rule in CLAUSE_PATTERNS:
        dim = rule["dimension"]
        new_c = new_doc["clauses"].get(dim)
        old_c = old_doc["clauses"].get(dim)

        if new_c and old_c:
            val_new = new_c["value"]
            val_old = old_c["value"]
            if val_new != val_old:
                conflicts.append(
                    {
                        "severity": "CRITICAL",
                        "dimension": dim,
                        "old_value": f"{val_old} {old_c['unit']}",
                        "new_value": f"{val_new} {new_c['unit']}",
                        "old_snippet": old_c["raw_match"],
                        "new_snippet": new_c["raw_match"],
                        "impact": "若新老文档同时存在，RAG 检索极易召回旧版标准导致误导员工报销！",
                    }
                )
        elif new_c and not old_c:
            conflicts.append(
                {
                    "severity": "NOTICE",
                    "dimension": dim,
                    "old_value": "旧版未明确",
                    "new_value": f"{new_c['value']} {new_c['unit']}",
                    "old_snippet": "N/A",
                    "new_snippet": new_c["raw_match"],
                    "impact": "新版新增条款规则，填补了旧版空白。",
                }
            )

    return conflicts


def print_conflict_report(
    new_doc: dict[str, Any], old_doc: dict[str, Any], conflicts: list[dict[str, Any]]
):
    """格式化打印冲突检测报告"""
    print(
        f"\n{Colors.BOLD}{Colors.CYAN}╔════════════════════════════════════════════════════════════════════════════════════╗{Colors.RESET}"
    )
    print(
        f"{Colors.BOLD}{Colors.CYAN}║             鑫恩华集团 · 制度版本冲突与条款歧义检测报告 (Conflict Audit)          ║{Colors.RESET}"
    )
    print(
        f"{Colors.BOLD}{Colors.CYAN}╚════════════════════════════════════════════════════════════════════════════════════╝{Colors.RESET}"
    )
    print(
        f"• 拟发布新规: {Colors.GREEN}{new_doc['file_name']}{Colors.RESET} ({new_doc['char_count']} 字)"
    )
    print(
        f"• 库中参照旧规: {Colors.YELLOW}{old_doc['file_name']}{Colors.RESET} ({old_doc['char_count']} 字)\n"
    )

    critical_count = sum(1 for c in conflicts if c["severity"] == "CRITICAL")
    print(
        f"检测汇总: 共比对 {len(CLAUSE_PATTERNS)} 项核心指标，发现 {Colors.RED}{critical_count} 处重大数值冲突{Colors.RESET}。\n"
    )

    print(f"{'严重程度':<10} | {'维度条款':<32} | {'旧版规则数值':<16} | {'新版拟定数值':<16}")
    print("-" * 84)
    for c in conflicts:
        sev = (
            f"{Colors.RED}CRITICAL{Colors.RESET}"
            if c["severity"] == "CRITICAL"
            else f"{Colors.BLUE}NOTICE{Colors.RESET}"
        )
        print(
            f"{sev:<19} | {c['dimension']:<32} | {c['old_value']:<16} | {Colors.BOLD}{c['new_value']:<16}{Colors.RESET}"
        )
        print(f'  {Colors.DIM}旧版原文: "{c["old_snippet"]}"{Colors.RESET}')
        print(f'  {Colors.DIM}新版原文: "{c["new_snippet"]}"{Colors.RESET}')
        print(f"  {Colors.YELLOW}⚡ 风险分析: {c['impact']}{Colors.RESET}\n")

    print("-" * 84)
    if critical_count > 0:
        print(
            f"{Colors.BOLD}{Colors.RED}🚫 知识发布门禁报警！检测到严重制度打架风险。{Colors.RESET}"
        )
        print("SOP 推荐处置建议:")
        print("1. 严禁直接追加新文档入库！必须执行版本迭代生命周期。")
        print(
            f"2. 调用 {Colors.CYAN}DocumentGovernanceService.retire_document(doc_id='{old_doc['file_name']}') {Colors.RESET}:"
        )
        print(
            f"   - 将旧规在 PGVector / Elasticsearch 中打标为 {Colors.YELLOW}status='deprecated'{Colors.RESET}；"
        )
        print("   - 批量驱逐 Redis 历史单轮问答缓存 (ChatCache)；")
        print("   - 确保新规生效后，默认检索物理下推谓词 status='active'，保障回答准确率。")
    else:
        print(f"{Colors.BOLD}{Colors.GREEN}✓ 冲突检测通过！未发现破坏性数值变更。{Colors.RESET}")


def main():
    parser = argparse.ArgumentParser(description="鑫恩华制度版本冲突检测工具")
    parser.add_argument(
        "--new",
        default="demo_docs/employee_handbook/02_差旅与报销管理制度.md",
        help="拟发布新规路径",
    )
    parser.add_argument(
        "--old",
        default="demo_docs/employee_handbook/14_鑫恩华已作废旧版差旅制度(2022版).md",
        help="库中旧规路径",
    )
    parser.add_argument("--json", action="store_true", help="以 JSON 格式输出")
    args = parser.parse_args()

    new_path = Path(args.new)
    old_path = Path(args.old)

    new_data = extract_policy_clauses(new_path)
    old_data = extract_policy_clauses(old_path)
    conflicts = compare_policy_versions(new_data, old_data)

    if args.json:
        print(
            json.dumps(
                {"new": new_data, "old": old_data, "conflicts": conflicts},
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        print_conflict_report(new_data, old_data, conflicts)


if __name__ == "__main__":
    main()
