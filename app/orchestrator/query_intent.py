"""意图标签归一与 JEV 意图判定（从 query_rewriter 拆出）。

两条判定路径（JEV System 1 Choice / 规则层）必须共用同一张映射表与同一组
置信度阈值，否则同一问题换条路径就换结论（T4 审计发现）。把这份"共同口径"
单独放一处，service 只负责编排。
"""

from __future__ import annotations

from typing import Any

import structlog

logger = structlog.get_logger(__name__)

# 意图标签归一：JEV 与 LLM 两条路径必须共用同一张映射表。
_INTENT_LABELS = ("knowledge", "open", "ambiguous")
_INTENT_ALIASES = {"capability": "open", "chitchat": "open", "chat": "open"}

# JEV Choice 灰区：最高概率不足 _INTENT_MIN_CONF，或领先优势不足 _INTENT_MIN_MARGIN 时
# 不硬判、退回规则层（规则层对"天气/新闻/闲聊"是确定性的）。
_INTENT_MIN_CONF = 0.55
_INTENT_MIN_MARGIN = 0.15


def normalize_intent(raw: object) -> str:
    """把 JEV / LLM 给出的意图标签统一映射到 knowledge|open|ambiguous。"""
    if not isinstance(raw, str):
        return "knowledge"
    label = raw.strip().lower()
    label = _INTENT_ALIASES.get(label, label)
    return label if label in _INTENT_LABELS else "knowledge"


# 意图判定的 JEV 问题定义：request preflight 与单点判定共用同一份，
# 否则两处指令漂移会导致同一问题换条路径换结论。
INTENT_QUESTION: dict[str, Any] = {
    "type": "choice",
    "instructions": "该用户问题的知识检索意图类型",
    "options": {
        "knowledge": "可从企业内部文档与知识库中查证的业务咨询",
        "open": "需要外部搜索的实时信息（天气、新闻、股票等）或日常闲聊",
        "capability": "询问助手本身的功能、用法或身份",
        "ambiguous": "信息不完整或模糊不清，需要澄清",
    },
}


def parse_intent_answers(answers: dict[str, Any]) -> tuple[str, float, float] | None:
    """解析 JEV 意图答案 → (choice, top, margin)；结构不符返回 None。"""
    res = answers.get("intent")
    if not isinstance(res, dict):
        return None
    choice = normalize_intent(res.get("choice"))
    dist = res.get("distribution")
    top = margin = 0.0
    if isinstance(dist, dict) and dist:
        probs = sorted(
            (float(v) for v in dist.values() if isinstance(v, (int, float))),
            reverse=True,
        )
        top = probs[0]
        margin = probs[0] - probs[1] if len(probs) > 1 else 1.0
    else:
        conf = res.get("confidence")
        top = float(conf) if isinstance(conf, (int, float)) else 0.0
        margin = 1.0  # 无分布时只靠置信度阈值把关
    return choice, top, margin


async def jev_decide_safe(question: str, parse):
    """调用 JEV 意图判定；开关关闭或异常时返回 None（调用方回退规则层）。"""
    from app.infra.jev_client import jev_decide

    return await jev_decide(
        "intent_detection_enabled",
        state=question,
        questions={"intent": INTENT_QUESTION},
        parse=parse,
        log_context="JEV intent in query rewriter",
    )


__all__ = [
    "_INTENT_ALIASES",
    "_INTENT_LABELS",
    "_INTENT_MIN_CONF",
    "_INTENT_MIN_MARGIN",
    "jev_decide_safe",
    "normalize_intent",
]
