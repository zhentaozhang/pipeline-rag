"""查询重写 + 子问题拆分 + AnswerHistoryContext 组装。

入口是 parse / normalizeRewriteResult / ruleBasedSplit / fallback；
needsRewrite 判是否走 LLM，looksLikeExplicitMultiQuestion 判多问题模式。
"""

import json
from dataclasses import dataclass, field
from typing import Any

import structlog

from app.common.text import clip_tail
from app.config import get_settings
from app.orchestrator.query_intent import (
    _INTENT_ALIASES,
    _INTENT_LABELS,
    _INTENT_MIN_CONF,
    _INTENT_MIN_MARGIN,
    jev_decide_safe,
    normalize_intent,
    parse_intent_answers,
)
from app.orchestrator.query_rules import (
    _FOLLOW_UP_HINTS,
    _FOLLOW_UP_ORDINAL_PATTERN,
    _FOLLOW_UP_REFERENCE_PATTERN,
    _MULTI_QUESTION_DELIMITERS,
    _NUMBERED_MULTI_PATTERN,
    _extract_recent_dialogue,
    _extract_recent_user_questions,
    _has_follow_up_reference,
    _looks_like_explicit_multi_question,
    _looks_like_follow_up_question,
    _needs_rewrite,
    _rule_based_split,
)

logger = structlog.get_logger(__name__)
settings = get_settings()

# 规则层与意图层已拆到 app.orchestrator.query_rules / query_intent；这里保留同名
# re-export，使既有的 "from app.orchestrator.query_rewriter import _needs_rewrite"
# 导入路径与测试无需改动。
__all__ = [
    "AnswerHistoryContextResult",
    "ChatQueryRewriteService",
    "RewriteResult",
    "_FOLLOW_UP_HINTS",
    "_FOLLOW_UP_ORDINAL_PATTERN",
    "_FOLLOW_UP_REFERENCE_PATTERN",
    "_INTENT_ALIASES",
    "_INTENT_LABELS",
    "_INTENT_MIN_CONF",
    "_INTENT_MIN_MARGIN",
    "_MULTI_QUESTION_DELIMITERS",
    "_NUMBERED_MULTI_PATTERN",
    "_extract_recent_dialogue",
    "_extract_recent_user_questions",
    "_has_follow_up_reference",
    "_looks_like_explicit_multi_question",
    "_looks_like_follow_up_question",
    "_needs_rewrite",
    "_rule_based_split",
    "jev_decide_safe",
    "normalize_intent",
]


@dataclass
class RewriteResult:
    rewritten: str
    sub_questions: list[str] = field(default_factory=list)
    keywords: list[str] = field(default_factory=list)  # 搜索关键词/技术术语
    is_ambiguous: bool = False
    clarification_hint: str | None = None
    raw_model_output: str | None = None
    needs_rewrite: bool = False  # 该问题是否需要改写（False = 无需改写，可跳过本阶段）
    # P0-1b: 意图分类合并进改写（原独立 IntentClassifyStage 的 LLM 调用）
    intent: str = "knowledge"  # knowledge | open | ambiguous
    intent_source: str = "unknown"  # jev | llm | rule —— 判定来源，便于排查"两套模型打架"


@dataclass
class AnswerHistoryContextResult:
    rendered_text: str = ""
    structured_context: str = ""
    recent_context: str = ""
    follow_up_question: bool = False
    total_budget: int = 0
    recent_budget: int = 0
    structured_budget: int = 0

    @property
    def is_empty(self) -> bool:
        return not self.rendered_text.strip()


class ChatQueryRewriteService:
    """
    查询重写服务。两阶段：
    1. 指代消解 — 结合最近对话补全省略成分
    2. 子问题拆分 — 复合问题拆成独立检索单元
    同时包含 AnswerHistoryContext 组装逻辑。
    """

    _PROMPT_HEADER = """你是一个面向 RAG 文档检索的查询改写专家。

任务：将【用户问题】改写为更适合向量检索和关键词检索的形式。
输出要求：只返回 JSON，不要输出额外解释。

JSON 格式：
{
  "rewrite": "改写后的独立问题（完整、书面的检索语句）",
  "should_split": false,
  "sub_questions": ["子问题1", "子问题2"],
  "keywords": ["关键词1", "关键词2", "关键词3"],
  "is_ambiguous": false,
  "clarification_hint": "",
  "intent": "knowledge"
}

意图规则（intent）：
1. knowledge — 问题可以从企业知识库文档中找到答案
2. open — 问题需要联网搜索实时信息（天气、新闻、股价、最新动态等）或明显闲聊（你好、谢谢）
3. ambiguous — 问题信息量不足，无法确定意图（如“查一下那个”）

改写规则（rewrite）：
1. 做指代消解、上下文补全、口语转书面化
2. 专有名词、技术术语（如 FastMCP、JWT、Depends、UploadFile 等）必须原样保留
3. 将模糊表达改为具体技术术语（如"那个参数"→"Depends 的参数"）
4. 不要发散扩写，不要添加原文没有的条件
5. 如果当前问题已经完整清晰，尽量少改

关键词规则（keywords）：
1. 提取 2-5 个最能描述问题核心的技术关键词/术语
2. 包含关键的技术名词、API 名称、框架名（如 FastMCP, Depends, JWT, tool, resource）
3. 关键词用于辅助向量检索，应选择文档中可能出现的高频技术词汇
4. 如果问题中文为主，关键词可以用中文

"""

    _SPLIT_RULES_LEGACY = """拆分规则（sub_questions）：
1. 默认 should_split=false，sub_questions 只保留 1 条
2. 只有原文显式存在多个独立问题时才拆分（多个问号、分号、换行、编号、明确"分别"）
3. 抽象对比、笼统追问一律不拆分"""

    SYSTEM_PROMPT = _PROMPT_HEADER + _SPLIT_RULES_LEGACY

    def __init__(self) -> None:
        from app.common.llm_client import get_chat_client

        self._client = get_chat_client()

    async def rewrite(
        self,
        question: str,
        memory_ctx: Any = None,
        intent: str = "knowledge",
        history_summary: str = "",
        force: bool = False,
        current_date_text: str = "",
        precomputed_jev_intent: tuple[str, float, float] | None = None,
        resolve_intent: bool = True,
    ) -> RewriteResult:
        """
        重写入口。force=True 时跳过 _needs_rewrite 检查，始终调用 LLM（用于评估场景）。
        """
        normalized_question = (question or "").strip()
        if not normalized_question:
            return RewriteResult(rewritten="", sub_questions=[], keywords=[])

        # Build history summary from memory context if not explicitly provided
        if not history_summary and memory_ctx and hasattr(memory_ctx, "to_prompt_text"):
            history_summary = memory_ctx.to_prompt_text()

        if not settings.rag.rewrite_enabled or (
            not force and not _needs_rewrite(normalized_question, history_summary)
        ):
            # P0-1b: 无需改写时进行意图判定（优先 JEV System 1 Choice）。
            # preflight 已经把同一个问题问过 JEV 时直接复用，避免第二次调用。
            # DOCUMENT 模式不使用意图分流，resolve_intent=False 可省掉这次 JEV。
            if resolve_intent:
                resolved_intent, intent_source = await self._resolve_intent(
                    normalized_question, precomputed=precomputed_jev_intent
                )
            else:
                resolved_intent, intent_source = "knowledge", "skipped"
            return RewriteResult(
                rewritten=normalized_question,
                sub_questions=[normalized_question],
                keywords=[],
                needs_rewrite=False,
                intent=resolved_intent,
                intent_source=intent_source,
            )

        # ── LLM rewrite ───────────────────────────────────────────────
        history_context = (history_summary or "").strip()
        # limit history turns budget per configuration
        rewrite_budget = max(200, settings.rag.rewrite_history_turns * 550)
        if len(history_context) > rewrite_budget:
            history_context = clip_tail(history_context, rewrite_budget)
        time_block = f"【当前基准时间】\n{current_date_text}\n\n" if current_date_text else ""
        prompt = f"{time_block}【最近对话】\n{history_context or '无历史上下文'}\n\n【用户问题】\n{normalized_question}"

        raw_output = ""
        try:
            from app.common.llm_client import llm_breaker

            system_prompt = self.SYSTEM_PROMPT
            create_kwargs: dict = {
                "model": settings.llm.model,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": prompt},
                ],
                "temperature": settings.rag.rewrite_temperature,
                "top_p": settings.rag.rewrite_top_p,
                "response_format": {"type": "json_object"},
                "extra_body": {"thinking": {"type": "disabled"}},
            }
            if settings.rag.rewrite_thinking:
                create_kwargs["extra_body"] = {"thinking": {"type": "enabled"}}
            async with llm_breaker():
                response = await self._client.chat.completions.create(**create_kwargs)
            content = response.choices[0].message.content
            if not content:
                raise ValueError("Empty response from LLM")

            from app.observability import get_active_tracer
            from app.observability.llm_observe import record_generation

            active_tracer = get_active_tracer()
            if active_tracer:
                usage = getattr(response, "usage", None)
                p_tokens = getattr(usage, "prompt_tokens", 0) if usage else 0
                c_tokens = getattr(usage, "completion_tokens", 0) if usage else 0
                record_generation(
                    active_tracer,
                    "query_rewrite_llm",
                    model=getattr(response, "model", None) or settings.llm.model,
                    input=prompt,
                    output=content,
                    prompt_tokens=p_tokens,
                    completion_tokens=c_tokens,
                )

            raw_output = content
            parsed = self._parse(content)
            result = self._normalize_rewrite_result(normalized_question, parsed, history_summary)
            if result and result.rewritten:
                result.raw_model_output = raw_output
                result.needs_rewrite = True
                logger.info(
                    "rag rewrite completed",
                    question=normalized_question[:50],
                    rewritten=result.rewritten[:50],
                    sub_count=len(result.sub_questions),
                )
                return result
            logger.warning(
                "rag rewrite result unusable, falling back to rule rewrite",
                question=normalized_question[:50],
                raw=(raw_output or "")[:50],
            )
        except Exception as e:
            logger.warning(
                "rag rewrite failed, falling back to rule rewrite",
                question=normalized_question[:50],
                error=str(e),
                exc_info=True,
            )

        # ── 规则拆分回退 ─────────────────────────────────────────────────
        rule_split = _rule_based_split(normalized_question, settings.rag.max_sub_questions)
        sub_qs = rule_split if len(rule_split) > 1 else [normalized_question]
        if len(sub_qs) > 1:
            logger.info(
                "rag rewrite fell back to rule splitting",
                question=normalized_question[:50],
                sub_count=len(sub_qs),
            )
        intent_from_rules, intent_source_from_rules = await self._resolve_intent(
            normalized_question
        )
        return RewriteResult(
            rewritten=normalized_question,
            sub_questions=sub_qs,
            keywords=[],
            needs_rewrite=True,
            intent=intent_from_rules,
            intent_source=intent_source_from_rules,
        )

    async def _resolve_intent(
        self,
        question: str,
        precomputed: tuple[str, float, float] | None = None,
    ) -> tuple[str, str]:
        """意图判定：JEV 高置信直接采用；灰区/不可用回退规则层。返回 (intent, source)。

        ``precomputed`` 来自请求级 preflight：同一问题已经问过 JEV 时不再重复调用；
        灰区判断与阈值仍在这里统一应用，避免两处口径漂移。
        """
        judge = precomputed
        if judge is None:
            judge = await jev_decide_safe(question, parse_intent_answers)
        if judge is not None:
            choice, top, margin = judge
            if top >= _INTENT_MIN_CONF and margin >= _INTENT_MIN_MARGIN:
                return choice, "jev"
            logger.info(
                "jev intent decision in gray zone, falling back to rule layer",
                choice=choice,
                top=round(top, 3),
                margin=round(margin, 3),
                question=question[:50],
            )
        return self._rule_based_intent(question), "rule"

    def _rule_based_intent(self, question: str) -> str:
        """规则意图判定：开放提问/闲聊/能力问答 → open，其余默认 knowledge（P0-1b）"""
        try:
            from app.orchestrator.intent_detector import (
                looks_like_capability_question,
                looks_like_open_chat_question,
            )

            if looks_like_capability_question(question) or looks_like_open_chat_question(
                question, requires_fresh_search=False
            ):
                return "open"
        except Exception as e:
            logger.warning(
                "rule based intent detection failed, defaulting to knowledge", error=str(e)
            )
        return "knowledge"

    def _parse(self, raw: str) -> dict | None:
        """解析 LLM 返回的 JSON。"""
        if not raw or not raw.strip():
            return None
        try:
            root = json.loads(raw.strip())
            rewrite = (root.get("rewrite", "") or "").strip()
            if not rewrite:
                return None
            should_split = root.get("should_split") if "should_split" in root else None
            sub_questions_raw = root.get("sub_questions")
            sub_questions = []
            if isinstance(sub_questions_raw, list):
                sub_questions = [str(s).strip() for s in sub_questions_raw if str(s).strip()]
            keywords_raw = root.get("keywords")
            keywords = []
            if isinstance(keywords_raw, list):
                keywords = [str(k).strip() for k in keywords_raw if str(k).strip()]
            intent = normalize_intent(root.get("intent"))
            return {
                "rewrite": rewrite,
                "should_split": should_split,
                "sub_questions": sub_questions,
                "keywords": keywords,
                "intent": intent,
            }
        except Exception as e:
            logger.warning(
                "failed to parse question rewrite json", raw=raw[:100], error=str(e), exc_info=True
            )
            return None

    def _normalize_rewrite_result(
        self,
        original_question: str,
        parsed: dict | None,
        history_summary: str = "",
    ) -> RewriteResult | None:
        """调解 LLM 输出与规则拆分的冲突。"""
        if not parsed:
            return None

        rewrite = parsed["rewrite"]
        if not rewrite:
            return None

        should_split_val = parsed.get("should_split")
        sub_questions = [s for s in parsed.get("sub_questions", []) if s]
        keywords = [k for k in parsed.get("keywords", []) if k]
        intent = normalize_intent(parsed.get("intent"))

        explicit_multi = _looks_like_explicit_multi_question(original_question)
        should_split = bool(should_split_val) if should_split_val is not None else explicit_multi

        if not should_split and not explicit_multi:
            sub_questions = [rewrite]
        elif not sub_questions and not should_split:
            fallback_split = _rule_based_split(original_question, settings.rag.max_sub_questions)
            sub_questions = fallback_split if len(fallback_split) > 1 else [rewrite]
        elif not sub_questions:
            sub_questions = [rewrite]

        # 只有 1 个子问题且不是 rewrite 且不应该 split，收敛为 rewrite
        if len(sub_questions) == 1 and sub_questions[0] != rewrite and not should_split:
            sub_questions = [rewrite]

        max_sub = settings.rag.max_sub_questions
        if len(sub_questions) > max_sub:
            sub_questions = sub_questions[:max_sub]

        return RewriteResult(
            rewritten=rewrite,
            sub_questions=sub_questions,
            keywords=keywords,
            intent=intent,
            intent_source="llm",
        )

    # ── AnswerHistoryContext 组装 ────────────────────────────────────────────

    def _assemble_answer_history(
        self,
        question: str,
        answer_recent_transcript: str,
    ) -> AnswerHistoryContextResult:
        normalized_question = (question or "").strip()
        recent_user_context = _extract_recent_user_questions(answer_recent_transcript)
        recent_dialogue = _extract_recent_dialogue(answer_recent_transcript) or recent_user_context
        total_budget = max(1, settings.rag.answer_history_max_chars)
        has_recent_context = bool(recent_user_context.strip())
        follow_up = _looks_like_follow_up_question(normalized_question, has_recent_context)

        if not follow_up or not has_recent_context:
            return AnswerHistoryContextResult(
                total_budget=total_budget,
                follow_up_question=follow_up,
            )

        recent_part = self._render_recent_context(recent_dialogue, total_budget)
        if not recent_part.strip():
            return AnswerHistoryContextResult(
                total_budget=total_budget,
                follow_up_question=follow_up,
            )

        return AnswerHistoryContextResult(
            rendered_text=recent_part,
            structured_context="",
            recent_context=recent_part,
            follow_up_question=follow_up,
            total_budget=total_budget,
            recent_budget=total_budget,
            structured_budget=0,
        )

    def _render_recent_context(self, recent_user_context: str, budget: int) -> str:
        if budget <= 0 or not recent_user_context.strip():
            return ""
        title = "对话承接上下文（仅用于理解指代，不作为事实证据）：\n"
        if budget <= len(title):
            return clip_tail(recent_user_context, budget)
        body = clip_tail(recent_user_context, budget - len(title))
        if not body.strip():
            return ""
        return title + body
