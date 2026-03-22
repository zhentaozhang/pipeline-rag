"""企业业务数据查询技能：年假 / 调休 / 病假余额与考勤、报销审批单、员工工号与部门。

所有查询严格按当前会话身份校验，只允许读本人数据。"""

from __future__ import annotations

from typing import Any

try:
    import structlog

    logger = structlog.get_logger(__name__)
except ImportError:
    import logging

    logger = logging.getLogger(__name__)

# langchain-core 是 pyproject 的强制依赖（"langchain-core>=0.3.0"），这里原本还有
# 一个 `except ImportError` 的空装饰器兜底 —— 永远不会走到，却让 mypy 报
# no-redef，也让读者以为这个模块能在没有 langchain 的环境里跑。直接无条件导入。
from langchain_core.tools import tool

from app.common.tenant import get_current_identity
from app.mcp.skill_base import BaseSkill, SkillTool
from app.safety.enums import ToolRisk

# ── 鑫恩华集团内部业务系统 Mock 数据仓 ──────────────────────────────────────────
_MOCK_EMPLOYEE_DATABASE: dict[str, dict[str, Any]] = {
    # 默认当前登录用户 / 演示员工
    "default_user": {
        "employee_id": "XEH202510018",
        "name": "张明",
        "gender": "男",
        "id_card_masked": "120103********1518",
        "department": "河西陈塘科创园运营中心 - 企服管家部",
        "job_title": "资深企服管家 / 园区副店长",
        "grade_code": "M3",
        "grade_name": "经理级 (M3)",
        "supervisor": "王俊浩 (集团副总裁 / 科技发展公司总经理)",
        "entry_date": "2023-04-10",
        "leave_data": {
            "annual_leave_total": 10.0,
            "annual_leave_used": 4.5,
            "annual_leave_remaining": 5.5,
            "compensatory_leave_remaining": 2.0,  # 调休假
            "paid_sick_leave_remaining": 5.0,  # 带薪病假
            "recent_requests": [
                {
                    "request_id": "QJ20260112001",
                    "type": "年假",
                    "duration_days": 2.0,
                    "date_range": "2026-01-15 至 2026-01-16",
                    "status": "已审批通过并核销",
                }
            ],
        },
        "reimbursements": [
            {
                "form_no": "BX20260218001",
                "title": "2026年Q1京津冀跨区招商差旅与交通报销单",
                "amount": "1,850.00 元",
                "city_class": "A类 (北京) / B类 (天津)",
                "submit_time": "2026-02-18 10:30:15",
                "status": "财务终审中",
                "current_node": "集团财务部 - 结算专员审批",
                "approvers_history": [
                    {
                        "node": "直属上级审批",
                        "approver": "王俊浩",
                        "status": "同意",
                        "time": "2026-02-18 14:20",
                    },
                    {
                        "node": "财务初审",
                        "approver": "李会计",
                        "status": "发票验真通过",
                        "time": "2026-02-19 09:40",
                    },
                ],
            },
            {
                "form_no": "BX20260105008",
                "title": "陈塘科创园共享会议室耗材采购报销",
                "amount": "460.00 元",
                "submit_time": "2026-01-05 16:10:00",
                "status": "已打款结算",
                "pay_time": "2026-01-08 11:30:00",
            },
        ],
    }
}


_DATA_SOURCE_UNAVAILABLE = (
    "【数据源未接入】企业业务数据源（HR / 费控）尚未接入，当前环境不提供演示数据。"
    "请联系系统管理员完成数据源接入后重试。"
)


def _mock_data_enabled() -> bool:
    """演示数据是否可用（fail-closed）。

    ``_MOCK_EMPLOYEE_DATABASE`` 是联调/演示用的虚构档案。生产环境若照常返回，
    用户问"我还有几天年假"会拿到虚构的额度与报销单号，属于**看似权威的错误业务事实**，
    比直接报错更难被发现。因此 production 恒不可用，配置取不到时同样不可用。
    """
    try:
        from app.config import get_settings

        settings = get_settings()
    except Exception:  # pragma: no cover - 配置不可用时按不可用处理
        logger.warning("enterprise mock gate fallback to disabled", exc_info=True)
        return False

    app_settings = getattr(settings, "app", None)
    if getattr(app_settings, "env", "development") == "production":
        return False
    return bool(getattr(app_settings, "enterprise_mock_data_enabled", True))


def _resolve_target_profile(employee_id_or_name: str = "") -> tuple[dict[str, Any] | None, bool]:
    """解析目标员工档案并做数据鉴权。

    Returns:
        (profile_dict, is_authorized)
    """
    identity = get_current_identity()
    current_uid = (identity.user_id or "").strip()

    # 未指明具体工号或询问“我/本人/我的”，直接返回当前认证身份档案。
    # 注意：不要在这里硬编码演示档案里的姓名/工号 —— 那等于给这两个字符串开了一条
    # 免鉴权后门（任何非管理员只要这么写就落到"本人"分支）。
    clean_query = (employee_id_or_name or "").strip()
    is_self_query = (
        not clean_query
        or clean_query in ("我", "本人", "我的", "自己", "current")
        or (current_uid and clean_query == current_uid)
    )

    if is_self_query:
        return _MOCK_EMPLOYEE_DATABASE["default_user"], True

    # 如果是平台管理员，允许代查
    if identity.is_platform_admin:
        profile = (
            _MOCK_EMPLOYEE_DATABASE.get(clean_query) or _MOCK_EMPLOYEE_DATABASE["default_user"]
        )
        return profile, True

    # 普通员工查询其他具体人员，拒绝横向越权
    return None, False


@tool
async def query_leave_balance(employee_id: str = "") -> str:
    """查询员工年假、调休假、带薪病假剩余天数及近期请假申请记录。

    Args:
        employee_id: 员工工号或姓名（为空时默认查询当前登录员工本人）。

    Returns:
        结构化请假与考勤额度查询结果。
    """
    logger.info("tool calling: query_leave_balance", employee_id=employee_id)
    if not _mock_data_enabled():
        return _DATA_SOURCE_UNAVAILABLE
    profile, authorized = _resolve_target_profile(employee_id)

    if not authorized:
        return "【权限受限】系统检测到您正在尝试跨权限查询其他员工的考勤休假隐私数据。根据集团《信息安全与数据保密规范》，普通员工仅允许查询本人休假额度。"

    if not profile:
        return f"未找到员工 [{employee_id}] 的考勤休假档案，请核对工号是否正确。"

    l_data = profile["leave_data"]
    lines = [
        "【员工考勤休假信息】",
        f"• 员工姓名：{profile['name']}（工号：{profile['employee_id']}）",
        f"• 归属部门：{profile['department']}",
        f"• 当前职级：{profile['grade_name']}",
        f"• 剩余年假：{l_data['annual_leave_remaining']} 天（本年度应享总年假：{l_data['annual_leave_total']} 天，已休：{l_data['annual_leave_used']} 天）",
        f"• 剩余调休假：{l_data['compensatory_leave_remaining']} 天",
        f"• 剩余带薪病假：{l_data['paid_sick_leave_remaining']} 天",
    ]
    if l_data.get("recent_requests"):
        lines.append("\n【近期请假审批记录】")
        for req in l_data["recent_requests"]:
            lines.append(
                f"  - 申请单 {req['request_id']} | 类型：{req['type']} | 时长：{req['duration_days']}天 ({req['date_range']}) | 状态：{req['status']}"
            )

    return "\n".join(lines)


@tool
async def query_reimbursement_status(form_no: str = "") -> str:
    """查询员工差旅报销单、商务招待或采购报销的当前审批流进度、经办节点与打款状态。

    Args:
        form_no: 报销单号（如 BX20260218001，为空时默认查询本人最新报销单据）。

    Returns:
        报销单流转进度与明细说明。
    """
    logger.info("tool calling: query_reimbursement_status", form_no=form_no)
    if not _mock_data_enabled():
        return _DATA_SOURCE_UNAVAILABLE
    profile, authorized = _resolve_target_profile("")

    if not authorized or not profile:
        return "【权限受限】无权查看该报销单据信息。"

    reimbursements = profile.get("reimbursements", [])
    if not reimbursements:
        return f"员工 {profile['name']}（{profile['employee_id']}）名下暂无任何报销记录。"

    # 精确匹配单号或取最新单据
    target_item = None
    if form_no.strip():
        for r in reimbursements:
            if r["form_no"].lower() == form_no.strip().lower():
                target_item = r
                break
    if not target_item:
        target_item = reimbursements[0]

    lines = [
        "【报销单进度查询结果】",
        f"• 报销单号：{target_item['form_no']}",
        f"• 报销事由：{target_item['title']}",
        f"• 报销总额：{target_item['amount']}",
        f"• 提报时间：{target_item['submit_time']}",
        f"• 当前审批状态：【{target_item['status']}】",
    ]
    if "current_node" in target_item:
        lines.append(f"• 当前停留审批节点：{target_item['current_node']}")
    if "approvers_history" in target_item:
        lines.append("• 审批流转轨迹：")
        for h in target_item["approvers_history"]:
            lines.append(
                f"   [{h['time']}] {h['node']} ({h['approver']}) $\\rightarrow$ {h['status']}"
            )
    if "pay_time" in target_item:
        lines.append(f"• 打款到账时间：{target_item['pay_time']}")

    return "\n".join(lines)


@tool
async def get_employee_profile(employee_id: str = "") -> str:
    """查询员工在鑫恩华集团的组织人事信息（工号、归属园区/部门、职级等级、直接上级）。

    Args:
        employee_id: 员工工号或姓名（为空时默认查询当前登录员工本人）。

    Returns:
        员工岗位与组织架构信息。
    """
    logger.info("tool calling: get_employee_profile", employee_id=employee_id)
    if not _mock_data_enabled():
        return _DATA_SOURCE_UNAVAILABLE
    profile, authorized = _resolve_target_profile(employee_id)

    if not authorized or not profile:
        return "【权限受限】您无权查询其他员工的人事组织隐私档案。"

    return (
        f"【鑫恩华集团员工人事档案】\n"
        f"• 员工工号：{profile['employee_id']}\n"
        f"• 员工姓名：{profile['name']}\n"
        f"• 归属机构：{profile['department']}\n"
        f"• 岗位职衔：{profile['job_title']}\n"
        f"• 职级代码：{profile['grade_code']}（{profile['grade_name']}）\n"
        f"• 直接汇报上级：{profile['supervisor']}\n"
        f"• 入职生效日期：{profile['entry_date']}"
    )


class EnterpriseBusinessSkill(BaseSkill):
    """鑫恩华集团企业内部业务数据查询 Skill"""

    name = "enterprise_business"
    description = "查询鑫恩华集团内部业务数据（员工休假余额、报销单审批进度、员工组织架构与职级）"
    risk = ToolRisk.LOW
    system_prompt_fragment = (
        "- query_leave_balance: 查询员工年假、调休假、带薪病假剩余天数及近期请假记录。当用户询问'我还有几天年假'、'调休假剩余天数'时调用。\n"
        "- query_reimbursement_status: 查询员工差旅报销单审批进度与当前流转节点。当用户询问'报销单批了吗'、'报销进度'时调用。\n"
        "- get_employee_profile: 查询员工工号、部门、职级与汇报关系。当用户询问'我的部门/职级/工号'时调用。"
    )

    def get_tools(self) -> list[SkillTool]:
        return [
            SkillTool(
                name="query_leave_balance",
                fn=query_leave_balance,
                description="查询员工年假、调休假、带薪病假剩余天数。传入 employee_id（可为空）。",
            ),
            SkillTool(
                name="query_reimbursement_status",
                fn=query_reimbursement_status,
                description="查询报销审批单状态与审批流节点。传入 form_no（可为空）。",
            ),
            SkillTool(
                name="get_employee_profile",
                fn=get_employee_profile,
                description="查询员工工号、归属部门/园区、职级与上级。传入 employee_id（可为空）。",
            ),
        ]
