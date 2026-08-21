"""意图与对话模式的规则判定（闲聊、能力询问、业务查询）。"""

from __future__ import annotations

import structlog

from app.common.enums import ChatQueryMode
from app.common.enums import normalize_chat_mode as _normalize_chat_mode
from app.common.text import safe_text
from app.config import get_settings

logger = structlog.get_logger(__name__)

_CAPABILITY_HINTS = {
    "你都能干什么",
    "你能做什么",
    "你可以做什么",
    "你会什么",
    "你是谁",
    "怎么用你",
    "你能帮我什么",
}

# 寒暄/致谢类，与"实时信息"无关，命中即走开放问答。
_CHITCHAT_HINTS = {"你好", "您好", "hello", "hi", "谢谢", "感谢", "再见", "拜拜"}


def resolve_deterministic_chitchat(question: str) -> str | None:
    """闲聊与套话 0ms 硬旁路：命中问候/感谢/告别等寒暄时直接返回固定模版，彻底不调用大模型。"""
    if not question:
        return None
    q = question.strip().lower()

    # 1. 问候类
    if q in {"你好", "您好", "hello", "hi", "早", "早上好", "下午好", "在吗", "在不在"}:
        return "您好！我是鑫恩华集团内部智能助手。已为您接入集团 15 篇最新规章与 24 个园区管理制度，请问有什么可以帮您？"

    # 2. 致谢类
    if q in {"谢谢", "感谢", "多谢", "非常感谢", "thanks", "thx"}:
        return "不客气！如果您在日常办公、差旅报销或园区运营中有其他疑问，随时向我提问。"

    # 3. 告别类
    if q in {"再见", "拜拜", "回聊", "bye", "goodbye"}:
        return "再见！祝您工作顺利，生活愉快！"

    # 4. 身份认知类
    if q in {"你是谁", "你叫什么", "介绍一下你自己"}:
        return "我是鑫恩华集团内部专属智能助手，基于私有化知识库部署，支持集团规章制度解答、园区管理公约咨询以及个人考勤假期查询。"

    return None


# 业务数据查询意图特征词（分流到企业工具调用）
_BUSINESS_QUERY_HINTS = {
    "年假",
    "调休假",
    "调休",
    "请假余额",
    "假期余额",
    "剩余天数",
    "剩余年假",
    "报销进度",
    "报销状态",
    "报销审批",
    "单据状态",
    "打款进度",
    "报销单批了",
    "我的部门",
    "我的工号",
    "我的职级",
    "个人信息",
    "个人档案",
    "直接主管",
    "我的上级",
    "职级",
}


def looks_like_business_query(question: str) -> bool:
    """是否命中企业内部业务数据查询意图（年假/报销进度/工号职级）。"""
    if not question:
        return False
    normalized = question.strip()
    return any(hint in normalized for hint in _BUSINESS_QUERY_HINTS)


def normalize_chat_mode_or_default(chat_mode: str) -> ChatQueryMode:
    """把前端传入的 chatMode 规范化，非法值降级为 AUTO_DOCUMENT。

    与 app.common.enums.normalize_chat_mode 不是同一个契约：那个抛 ValueError，这个吞掉异常
    打降级指标。改名后语义在 import 处即可见。"""
    try:
        return _normalize_chat_mode(chat_mode)
    except ValueError:
        # 体检 C5：静默降级可见化
        from app.observability.metrics import DEGRADATION_TOTAL

        DEGRADATION_TOTAL.labels(reason="invalid_chat_mode").inc()
        logger.warning("chat_mode degraded to AUTO_DOCUMENT", raw=chat_mode)
        return ChatQueryMode.AUTO_DOCUMENT


def looks_like_capability_question(question: str) -> bool:
    if not question:
        return False
    return any(hint in question for hint in _CAPABILITY_HINTS)


def looks_like_open_chat_question(question: str, requires_fresh_search: bool) -> bool:
    """问题是否应分流到开放问答（ReAct Agent + 联网检索）。

    依据只有 requires_fresh_search 与实时信息领域词/寒暄词，**不含时间限定词**；
    原因见 docs/engineering-notes.md「app/orchestrator/intent_detector.py」。
    """
    if not question:
        return False
    if requires_fresh_search:
        return True

    from app.orchestrator.time_helper import TimeSensitiveQueryHelper

    if TimeSensitiveQueryHelper.is_fresh_info_domain(question):
        return True
    return any(hint in question for hint in _CHITCHAT_HINTS)


def build_open_chat_suggestion() -> str:
    """「该问题更像开放式提问」的提示文案。

    与分流判定解耦：调整措辞不应影响路由行为，反之亦然。
    """
    return (
        "当前你正在使用\u201c当前文档问答\u201d模式，我只能基于所选文档回答。"
        "这个问题更像开放式提问，例如天气、最新信息或一般交流。"
        "如果你想继续问这类问题，请切换到\u201c开放式提问\u201d模式。"
    )


def build_document_mode_no_evidence_reply(question: str, requires_fresh_search: bool) -> str:
    settings = get_settings()
    normalized_question = safe_text(question)
    if looks_like_capability_question(normalized_question):
        return (
            "当前你正在使用\u201c当前文档问答\u201d模式，我会优先基于所选文档回答。"
            "这个问题更像是在询问助手能力，而不是当前文档内容。"
            "如果你想了解我能做什么，请切换到\u201c开放式提问\u201d模式。"
        )
    if looks_like_open_chat_question(normalized_question, requires_fresh_search):
        return build_open_chat_suggestion()
    return (
        settings.rag.no_evidence_reply
        or "当前没有从当前文档中检索到足够证据，暂时不能给出可靠结论。"
        "你可以补充更具体的标题、术语或关键词后再试。"
    )
