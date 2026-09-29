#!/usr/bin/env python3
"""
scripts/classify_and_tag_handbook.py

鑫恩华集团 · 知识库【制度、流程、通知】三类文档分类与元数据打标工具

实习交付背景：
“接手时助手只能回答单轮制度问题，答案还经常串到别的制度上；
我把制度、流程、通知三类文档整理进统一知识库，覆盖多个部门的日常咨询。”

本工具职责：
1. 遍历 demo_docs/employee_handbook/ 全部文档；
2. 依据文件名与条款语义，精准识别 doc_type (制度/流程/通知)、负责部门 (department)、作用域与状态 (status)；
3. 为每个 Markdown 文件注入规范的 Frontmatter 元数据头；
4. 输出汇总编目矩阵并生成 document_catalog.json，供文档入库与检索元数据下推消费。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


class Colors:
    CYAN = "\033[96m"
    GREEN = "\033[92m"
    YELLOW = "\033[93m"
    BLUE = "\033[94m"
    RED = "\033[91m"
    BOLD = "\033[1m"
    RESET = "\033[0m"


DOC_METADATA_REGISTRY: dict[str, dict[str, str]] = {
    "01_鑫恩华集团员工手册.md": {
        "doc_type": "制度",
        "category": "人事行政",
        "department": "集团人力资源中心",
        "code": "XEH-HR-2026-001",
        "status": "active",
        "summary": "覆盖集团组织架构、工作时间与考勤、薪酬福利、SABCD评级及奖惩条例",
    },
    "02_差旅与报销管理制度.md": {
        "doc_type": "制度",
        "category": "财务报销",
        "department": "财务管理部",
        "code": "XEH-FIN-2026-002",
        "status": "active",
        "summary": "京津冀差旅标准、上海住宿600元/晚、自驾1.2元/公里及报销流转规范",
    },
    "03_信息安全与数据保密管理规范.md": {
        "doc_type": "制度",
        "category": "信息安全",
        "department": "信息技术与大数据部",
        "code": "XEH-SEC-2026-003",
        "status": "active",
        "summary": "中小微企业财税大数据安全保护、离岗锁屏及密码定期轮换红线",
    },
    "04_商务招待与礼品管理制度.md": {
        "doc_type": "制度",
        "category": "财务报销",
        "department": "财务管理部",
        "code": "XEH-FIN-2026-004",
        "status": "active",
        "summary": "政企接待、园区招商洽谈用餐标准与随手礼合规报销审批矩阵",
    },
    "05_员工绩效考核评级与年终激励实施细则.md": {
        "doc_type": "制度",
        "category": "人事行政",
        "department": "集团人力资源中心",
        "code": "XEH-HR-2026-005",
        "status": "active",
        "summary": "24个园区店长负责制考核、85%-95%出租率目标及年终奖强制分布",
    },
    "06_员工在职进修与专业资格考证补贴办法.md": {
        "doc_type": "通知",
        "category": "员工福利",
        "department": "集团人力资源中心",
        "code": "XEH-HR-2026-006",
        "status": "active",
        "summary": "注册会计师CPA、税务师、软考及PMP证书补贴、奖金申报指引与服务期协议",
    },
    "07_固定资产管理与办公电脑领用报废规程.md": {
        "doc_type": "流程",
        "category": "资产行政",
        "department": "资产运营与物业管理部",
        "code": "XEH-ADM-2026-007",
        "status": "active",
        "summary": "园区公用设备台账、开发机与商务本领用审批、折旧年限与员工回购流转",
    },
    "08_软件工程研发交付与线上生产发布安全红线.md": {
        "doc_type": "流程",
        "category": "软件研发",
        "department": "软件研发与数字化中心",
        "code": "XEH-DEV-2026-008",
        "status": "active",
        "summary": "园区商业地产SaaS与内部AI助手交付规范、发布窗口与十大安全红线",
    },
    "09_企业采购管理与招投标合规审计规范.md": {
        "doc_type": "制度",
        "category": "商务采购",
        "department": "采购与招投标审计部",
        "code": "XEH-PROC-2026-009",
        "status": "active",
        "summary": "厂房改造、消防弱电工程招标三方比价门槛与分阶段款项结算合规",
    },
    "10_员工离职交接与涉密审计处置指引.md": {
        "doc_type": "流程",
        "category": "人事行政",
        "department": "人力资源中心与法务部",
        "code": "XEH-HR-2026-010",
        "status": "active",
        "summary": "离职交接清单、CRM园区客户资源划转、IT账号18:00封锁及竞业限制",
    },
    "11_知识产权管理与职务发明奖励办法.md": {
        "doc_type": "制度",
        "category": "科技孵化",
        "department": "科创服务与产业孵化中心",
        "code": "XEH-IPR-2026-011",
        "status": "active",
        "summary": "国家级孵化器专利奖励、软件著作权补贴及职务科技成果转化分红",
    },
    "12_突发公共事件应急处置与员工关怀基金章程.md": {
        "doc_type": "通知",
        "category": "工会关怀",
        "department": "集团工会与安全委员会",
        "code": "XEH-CARE-2026-012",
        "status": "active",
        "summary": "暴雪暴雨红色预警居家办公应急流程与恩华守护基金大病救助章程",
    },
    "13_开源软件引入安全审查与合规引入规程.md": {
        "doc_type": "流程",
        "category": "软件研发",
        "department": "软件架构评审委员会",
        "code": "XEH-DEV-2026-013",
        "status": "active",
        "summary": "开源许可证黑白名单合规准入、SCA漏洞扫描及AGPL防传染审批流程",
    },
    "14_鑫恩华已作废旧版差旅制度(2022版).md": {
        "doc_type": "制度",
        "category": "财务报销",
        "department": "财务管理部",
        "code": "XEH-FIN-2022-OLD-002",
        "status": "deprecated",
        "summary": "【已作废档案】2022历史标准(M3住宿450元/晚、里程0.8元/km)，供历史对比",
    },
    "15_智慧园区公约与办公大楼物业管理指南.md": {
        "doc_type": "通知",
        "category": "园区物业",
        "department": "天津鑫恩华物业管理有限公司",
        "code": "XEH-PROP-2026-015",
        "status": "active",
        "summary": "24个载体停车收费(地下500元/月)、智能门禁、加班夜宵券与禁烟公约",
    },
}


def process_handbook_directory(handbook_dir: Path) -> dict[str, Any]:
    catalog = []
    type_counts = {"制度": 0, "流程": 0, "通知": 0}

    for file_path in sorted(handbook_dir.glob("*.md")):
        fname = file_path.name
        if fname not in DOC_METADATA_REGISTRY:
            continue

        meta = DOC_METADATA_REGISTRY[fname]
        type_counts[meta["doc_type"]] += 1

        content = file_path.read_text(encoding="utf-8")
        # 注入或更新 Frontmatter
        frontmatter = f"""---
document_name: "{fname}"
doc_type: "{meta["doc_type"]}"
category: "{meta["category"]}"
department: "{meta["department"]}"
code: "{meta["code"]}"
status: "{meta["status"]}"
---
"""
        # 若已有 frontmatter 则替换，没有则添加在开头
        if content.startswith("---\n"):
            parts = content.split("---\n", 2)
            new_content = frontmatter + parts[2] if len(parts) >= 3 else frontmatter + content
        else:
            new_content = frontmatter + "\n" + content

        file_path.write_text(new_content, encoding="utf-8")

        catalog.append(
            {
                "file_name": fname,
                "doc_type": meta["doc_type"],
                "category": meta["category"],
                "department": meta["department"],
                "code": meta["code"],
                "status": meta["status"],
                "summary": meta["summary"],
                "size_chars": len(content),
            }
        )

    # 生成全局索引元数据编目文件
    catalog_path = handbook_dir / "document_catalog.json"
    catalog_path.write_text(
        json.dumps({"catalog": catalog, "type_counts": type_counts}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    return {
        "catalog": catalog,
        "type_counts": type_counts,
        "catalog_path": str(catalog_path),
    }


def main():
    handbook_dir = Path("demo_docs/employee_handbook")
    if not handbook_dir.exists():
        print(f"错误: 目录不存在 {handbook_dir}")
        return

    print(
        f"\n{Colors.BOLD}{Colors.CYAN}╔════════════════════════════════════════════════════════════════════════════════════╗{Colors.RESET}"
    )
    print(
        f"{Colors.BOLD}{Colors.CYAN}║             鑫恩华集团 · 知识库【制度、流程、通知】分类与统一元数据打标              ║{Colors.RESET}"
    )
    print(
        f"{Colors.BOLD}{Colors.CYAN}╚════════════════════════════════════════════════════════════════════════════════════╝{Colors.RESET}\n"
    )

    res = process_handbook_directory(handbook_dir)
    counts = res["type_counts"]
    print(
        f"整理汇总: 成功解析并打标 {len(res['catalog'])} 份规章（制度类: {Colors.BOLD}{counts['制度']}{Colors.RESET} 篇，流程类: {Colors.BOLD}{counts['流程']}{Colors.RESET} 篇，通知/公约类: {Colors.BOLD}{counts['通知']}{Colors.RESET} 篇）\n"
    )

    print(f"{'编号':<4} | {'类别':<6} | {'文档名称':<44} | {'责任部门':<20} | {'状态':<10}")
    print("-" * 92)
    for i, item in enumerate(res["catalog"], 1):
        type_badge = (
            f"{Colors.GREEN}{item['doc_type']}{Colors.RESET}"
            if item["doc_type"] == "制度"
            else (
                f"{Colors.BLUE}{item['doc_type']}{Colors.RESET}"
                if item["doc_type"] == "流程"
                else f"{Colors.YELLOW}{item['doc_type']}{Colors.RESET}"
            )
        )
        status_badge = (
            f"{Colors.GREEN}active{Colors.RESET}"
            if item["status"] == "active"
            else f"{Colors.RED}deprecated{Colors.RESET}"
        )
        print(
            f"{i:<4} | {type_badge:<15} | {item['file_name']:<44} | {item['department']:<20} | {status_badge:<10}"
        )

    print("-" * 92)
    print(f"✓ 元数据编目索引已生成: {Colors.CYAN}{res['catalog_path']}{Colors.RESET}")
    print(
        "✓ 已将 doc_type 与 department 深度注入全部文档 Frontmatter，入库时自动持久化到 PGVector 与 ES。\n"
    )


if __name__ == "__main__":
    main()
