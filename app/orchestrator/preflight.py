"""请求级 JEV 预判：把「意图判定」与「导航意图判定」合并成一次调用。

护栏的语义安全扫描（``jev_input_scan``）不在这里——安全结论不能和可能被注入污染的
其他判定混在同一次调用里。这里只合并两个非安全头，失败时返回 None，由下游各自回退
到原有的单点调用。
"""

from __future__ import annotations

from dataclasses import dataclass

import structlog

from app.config import get_settings
from app.orchestrator.navigation_analyzer import NAV_INTENT_QUESTION, parse_nav_intent_answers
from app.orchestrator.query_intent import INTENT_QUESTION, parse_intent_answers

logger = structlog.get_logger(__name__)


@dataclass(frozen=True)
class PreflightResult:
    """预判结果。字段为 None 表示「没问 / 没答上来」，调用方应走各自的原路径。"""

    intent_jev: tuple[str, float, float] | None = None
    nav_intent: bool | None = None


async def decide_preflight(
    question: str, *, need_intent: bool = True, need_nav: bool = True
) -> PreflightResult | None:
    text = (question or "").strip()
    if not text:
        return None

    jev_cfg = getattr(get_settings(), "jev", None)
    if jev_cfg is None:
        return None
    ask_intent = need_intent and bool(getattr(jev_cfg, "intent_detection_enabled", False))
    ask_nav = need_nav and bool(getattr(jev_cfg, "navigation_intent_enabled", False))
    if not ask_intent and not ask_nav:
        return None

    questions: dict[str, dict] = {}
    if ask_intent:
        questions["intent"] = INTENT_QUESTION
    if ask_nav:
        questions["has_nav_intent"] = NAV_INTENT_QUESTION

    try:
        from app.infra.jev_client import get_jev_client

        answers = await get_jev_client().system_one(state=text, questions=questions)
    except Exception:
        # 预判是纯优化：失败只回落单点调用，绝不能影响主链路。
        logger.warning("jev_preflight_failed", question=text[:50], exc_info=True)
        return None

    if not answers:
        return None

    intent = parse_intent_answers(answers) if ask_intent else None
    nav = parse_nav_intent_answers(answers) if ask_nav else None
    if intent is None and nav is None:
        return None
    return PreflightResult(intent_jev=intent, nav_intent=nav)
