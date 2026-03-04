"""会话摘要构建：把滑出窗口的轮次压成一份可重放的摘要快照。

摘要是对 exchange 原始日志的派生视图：真源永远是原始轮次，本模块只增量地构建新快照，
不回写、不删除历史。压缩分两层——compress() 是纯函数（同输入同输出、不读库、不调模型），
ConversationCompactor 负责取数、调模型润色、CAS 写指针，并在模型不可用时回落到纯函数结果。

读取窗口与 Prompt 渲染见 app/chat/history.py，读策略与策略名归一见 app/chat/memory_policy.py。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import structlog
from sqlalchemy import func, select
from sqlalchemy import update as sa_update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.chat.history import (
    MAX_GOAL_LENGTH,
    MAX_ITEM_LENGTH,
    MAX_SECTION_ITEMS,
    ConversationSummaryPayload,
    deduplicate_and_limit,
    extract_retrieval_hints,
    render_summary_text,
)
from app.chat.transcript_renderer import TranscriptRenderer, clip_text
from app.common.enums import ChatTurnStatus
from app.config import get_settings

logger = structlog.get_logger(__name__)
settings = get_settings()

__all__ = [
    "COMPACTION_MAX_ATTEMPTS",
    "CompactionConflict",
    "CompactionPolicy",
    "ConversationCompactor",
    "compress",
    "compute_pending_overflow",
    "count_pending_turns",
    "merge_summary_payloads",
    "select_overflow_batches",
    "should_dispatch_compaction",
]

COMPACTION_MAX_ATTEMPTS = 3


@dataclass(frozen=True)
class CompactionPolicy:
    """压缩预算：窗口保留多少轮、摘要保留多少字、每批吃多少轮、攒够多少才触发。"""

    window_size: int = 4
    max_summary_chars: int = 1400
    batch_size: int = 6
    min_overflow: int = 3

    @classmethod
    def from_settings(cls) -> CompactionPolicy:
        memory = settings.memory
        return cls(
            window_size=int(memory.window_size),
            max_summary_chars=int(memory.max_summary_chars),
            batch_size=int(memory.summary_batch_size or 4),
            min_overflow=int(memory.compression_min_overflow),
        )

    async def merge(
        self,
        existing: ConversationSummaryPayload,
        batch: list[Any],
        *,
        use_llm: bool = True,
    ) -> ConversationSummaryPayload:
        """把一批轮次并进摘要：先试模型润色，失败退回规则摘要（永远不会抛）。"""
        if use_llm:
            merged = await _llm_merge(existing, batch)
            if merged is not None:
                return _normalize_payload(merged, self.max_summary_chars)
        return compress(existing, batch, self)


class CompactionConflict(RuntimeError):
    """重试到上限仍被并发写覆盖（版本 CAS 全败）。"""

    def __init__(self, conversation_id: str, attempts: int) -> None:
        super().__init__(
            f"conversation {conversation_id} compaction conflicted after {attempts} attempts"
        )
        self.conversation_id = conversation_id
        self.attempts = attempts


# ── 纯函数层 ──────────────────────────────────────────────────────────────────


def compute_pending_overflow(pending_turns: int, window_size: int) -> int:
    """滑出窗口的积压轮次数（负数与非法输入按 0 处理）。"""
    return max(0, int(pending_turns) - max(0, int(window_size)))


def should_dispatch_compaction(pending_turns: int, window_size: int, min_overflow: int = 1) -> bool:
    """积压是否达到触发阈值：攒够 min_overflow 轮再压，避免逐轮各跑一次合并。"""
    return compute_pending_overflow(pending_turns, window_size) >= max(1, int(min_overflow))


def select_overflow_batches(
    exchanges: list[Any], window_size: int, batch_size: int
) -> list[list[Any]]:
    """把滑出窗口的轮次按 batch_size 切批（窗口内的轮次不动）。"""
    overflow_count = max(0, len(exchanges) - max(0, window_size))
    step = max(1, batch_size)
    overflow = exchanges[:overflow_count]
    return [overflow[i : i + step] for i in range(0, overflow_count, step)]


def _fallback_summary(
    existing: ConversationSummaryPayload, batch: list[Any], *, max_chars: int | None = None
) -> ConversationSummaryPayload:
    """模型不可用时的规则摘要：只追加“用户关注 / 已有结论”，不改写已有条目。

    Args:
        existing: 上一版摘要（deep copy 后修改，入参不变）。
        batch: 本轮要并进去的 exchange 列表。
        max_chars: 摘要字数预算；None 时取当前配置。
    """
    merged = existing.model_copy(deep=True)
    highlights: list[str] = []
    for exchange in batch:
        question = getattr(exchange, "question", "") or ""
        answer = getattr(exchange, "answer", "") or ""
        if question.strip():
            highlights.append(f"用户关注：{clip_text(question.strip(), MAX_ITEM_LENGTH)}")
        if answer.strip():
            highlights.append(f"已有结论：{clip_text(answer.strip(), MAX_ITEM_LENGTH)}")
    if highlights:
        extra = "\n".join(highlights[:4])
        merged.summary = clip_text(
            f"{merged.summary}\n{extra}".strip() if merged.summary else extra,
            max_chars if max_chars is not None else _policy_max_chars(),
        )
    if not merged.conversation_goal:
        last_question = next(
            (getattr(e, "question", "") for e in reversed(batch) if getattr(e, "question", "")),
            "",
        )
        merged.conversation_goal = clip_text(last_question.strip(), MAX_GOAL_LENGTH)
    questions = [getattr(e, "question", "") for e in batch if getattr(e, "question", "")]
    merged.pending_questions = deduplicate_and_limit(
        list(merged.pending_questions) + [clip_text(q.strip(), MAX_ITEM_LENGTH) for q in questions]
    )
    hints: list[str] = []
    for question in questions:
        hints.extend(extract_retrieval_hints(question))
    merged.retrieval_hints = deduplicate_and_limit(list(merged.retrieval_hints) + hints)
    return merged


def _policy_max_chars() -> int:
    return CompactionPolicy.from_settings().max_summary_chars


def _synthesize_summary(payload: ConversationSummaryPayload, max_chars: int) -> str:
    """没有任何自由文本摘要时，用结构化字段拼一句（保证快照永远非空）。"""
    parts: list[str] = []
    if payload.conversation_goal:
        parts.append(f"目标：{clip_text(payload.conversation_goal, MAX_GOAL_LENGTH)}")
    if payload.stable_facts:
        parts.append("事实：" + "；".join(payload.stable_facts[:MAX_SECTION_ITEMS]))
    if payload.pending_questions:
        parts.append("待跟进：" + "；".join(payload.pending_questions[:MAX_SECTION_ITEMS]))
    return clip_text("；".join(parts), max_chars)


def _normalize_payload(
    payload: ConversationSummaryPayload, max_chars: int
) -> ConversationSummaryPayload:
    """统一裁剪到预算内，并保证 summary 非空。"""
    normalized = payload.model_copy(deep=True)
    normalized.summary = clip_text((normalized.summary or "").strip(), max_chars)
    if not normalized.summary:
        normalized.summary = _synthesize_summary(normalized, max_chars)
    normalized.conversation_goal = clip_text(normalized.conversation_goal or "", MAX_GOAL_LENGTH)
    normalized.stable_facts = deduplicate_and_limit(list(normalized.stable_facts))
    normalized.user_preferences = deduplicate_and_limit(list(normalized.user_preferences))
    normalized.resolved_points = deduplicate_and_limit(list(normalized.resolved_points))
    normalized.pending_questions = deduplicate_and_limit(list(normalized.pending_questions))
    normalized.retrieval_hints = deduplicate_and_limit(list(normalized.retrieval_hints))
    return normalized


def compress(
    existing: ConversationSummaryPayload,
    batch: list[Any],
    policy: CompactionPolicy | None = None,
) -> ConversationSummaryPayload:
    """把一批滑出窗口的轮次并进摘要——纯函数，不读库、不调模型、不看全局配置。

    Args:
        existing: 上一版摘要（不可变，函数内 deep copy）。
        batch: 本轮要并进去的 exchange 列表（只读 question / answer）。
        policy: 预算；None 时取当前配置，显式传入可让单测完全脱离环境。

    Returns:
        新的摘要 payload（裁剪到 max_summary_chars，summary 非空）。
    """
    effective = policy or CompactionPolicy.from_settings()
    merged = _fallback_summary(existing, batch, max_chars=effective.max_summary_chars)
    return _normalize_payload(merged, effective.max_summary_chars)


async def count_pending_turns(db: AsyncSession, conversation_id: str) -> int:
    """已提交但尚未被摘要覆盖的轮次数（以指针表的 covered_exchange_id 为水位）。"""
    from app.db.models.conversation import ConversationExchange, ConversationMemory

    covered = (
        select(func.coalesce(ConversationMemory.covered_exchange_id, 0))
        .where(ConversationMemory.conversation_id == conversation_id)
        .scalar_subquery()
    )
    stmt = select(ConversationExchange.id).where(
        ConversationExchange.conversation_id == conversation_id,
        ConversationExchange.turn_status == ChatTurnStatus.COMPLETED,
        func.trim(func.coalesce(ConversationExchange.question, "")) != "",
        ConversationExchange.id > func.coalesce(covered, 0),
    )
    result = await db.execute(stmt)
    return len(result.scalars().all())


# ── 编排层 ────────────────────────────────────────────────────────────────────


class ConversationCompactor:
    """把滑出窗口的轮次压成新摘要快照，并把指针表推到最新覆盖点。

    写入只做两件事：往快照表追加一行、用版本 CAS 推进指针行。
    并发写时后到者失败重试，重试仍失败就放弃——旧快照仍然自洽，不需要回滚。
    """

    def __init__(self, policy: CompactionPolicy | None = None, *, use_llm: bool = True) -> None:
        self._policy = policy
        self.use_llm = use_llm

    @property
    def policy(self) -> CompactionPolicy:
        """显式传入则用传入的预算，否则每次现读配置（配置可在运行中被改）。"""
        return self._policy or CompactionPolicy.from_settings()

    async def compact(
        self,
        conversation_id: str,
        db: AsyncSession,
        known_exchange_id: int | None = None,
    ) -> int | None:
        """压一轮摘要，返回新的覆盖点 exchange id；没有需要压的轮次时返回 None。"""
        from app.db.models.conversation import ConversationExchange

        pointer = await self._load_pointer(db, conversation_id)
        covered_exchange_id = int(getattr(pointer, "covered_exchange_id", 0) or 0)

        stmt = select(ConversationExchange).where(
            ConversationExchange.conversation_id == conversation_id
        )
        if known_exchange_id:
            stmt = stmt.where(ConversationExchange.id <= known_exchange_id)
        stmt = stmt.order_by(ConversationExchange.id)
        result = await db.execute(stmt)
        exchanges = [
            e
            for e in result.scalars().all()
            if e.turn_status == ChatTurnStatus.COMPLETED and e.question and e.question.strip()
        ]
        pending = [e for e in exchanges if (e.id or 0) > covered_exchange_id]
        batches = select_overflow_batches(pending, self.policy.window_size, self.policy.batch_size)
        if not batches:
            return None

        existing = self._parse_payload(getattr(pointer, "summary_json", None))
        summary = existing
        last_covered_id = covered_exchange_id
        for batch in batches:
            summary = await self.policy.merge(summary, batch, use_llm=self.use_llm)
            last_covered_id = int(batch[-1].id or last_covered_id)

        covered_total = sum(1 for e in exchanges if (e.id or 0) <= last_covered_id)
        await self._commit_snapshot(
            db,
            conversation_id=conversation_id,
            summary=summary,
            last_covered_id=last_covered_id,
            covered_total=covered_total,
            pointer=pointer,
        )
        logger.info(
            "conversation compacted",
            conversation_id=conversation_id,
            covered_exchange_id=last_covered_id,
            covered_exchange_count=covered_total,
        )
        return last_covered_id

    @staticmethod
    async def _load_pointer(db: AsyncSession, conversation_id: str) -> Any:
        from app.db.models.conversation import ConversationMemory

        result = await db.execute(
            select(ConversationMemory).where(ConversationMemory.conversation_id == conversation_id)
        )
        return result.scalar_one_or_none()

    @staticmethod
    def _parse_payload(raw: str | None) -> ConversationSummaryPayload:
        if not raw:
            return ConversationSummaryPayload()
        try:
            return ConversationSummaryPayload.model_validate_json(raw)
        except Exception as exc:  # 历史行可能是旧格式，退化成纯文本摘要继续增量
            logger.warning("stored summary payload unparsable, continue as text", error=str(exc))
            return ConversationSummaryPayload(summary=raw)

    async def _commit_snapshot(
        self,
        db: AsyncSession,
        *,
        conversation_id: str,
        summary: ConversationSummaryPayload,
        last_covered_id: int,
        covered_total: int,
        pointer: Any,
    ) -> None:
        """同一事务里追加一版快照并推进指针（CAS 失败连快照一起回滚）。"""
        from app.db.models.conversation import ConversationMemory, ConversationSummarySnapshot

        summary_json = summary.model_dump_json(by_alias=True)
        summary_text = render_summary_text(summary, max_chars=self.policy.max_summary_chars)

        if pointer is None:
            db.add(
                ConversationMemory(
                    conversation_id=conversation_id,
                    covered_exchange_id=last_covered_id,
                    covered_exchange_count=covered_total,
                    compression_count=1,
                    summary_version=1,
                    summary_text=summary_text,
                    summary_json=summary_json,
                )
            )
            db.add(
                ConversationSummarySnapshot(
                    conversation_id=conversation_id,
                    version=1,
                    covered_exchange_id=last_covered_id,
                    covered_exchange_count=covered_total,
                    summary_text=summary_text,
                    summary_json=summary_json,
                )
            )
            try:
                await db.commit()
                return
            except IntegrityError:
                # 并发首次写入：另一个任务先建了指针行，回滚后转为 CAS 重试
                await db.rollback()
                pointer = await self._load_pointer(db, conversation_id)

        expected_version = int(getattr(pointer, "summary_version", 0) or 0)
        for attempt in range(1, COMPACTION_MAX_ATTEMPTS + 1):
            next_version = expected_version + 1
            result = await db.execute(
                sa_update(ConversationMemory)
                .where(
                    ConversationMemory.conversation_id == conversation_id,
                    func.coalesce(ConversationMemory.summary_version, 0) == expected_version,
                )
                .values(
                    summary_json=summary_json,
                    summary_text=summary_text,
                    covered_exchange_id=last_covered_id,
                    covered_exchange_count=covered_total,
                    compression_count=func.coalesce(ConversationMemory.compression_count, 0) + 1,
                    summary_version=next_version,
                )
            )
            if int(getattr(result, "rowcount", 0) or 0) > 0:
                db.add(
                    ConversationSummarySnapshot(
                        conversation_id=conversation_id,
                        version=next_version,
                        covered_exchange_id=last_covered_id,
                        covered_exchange_count=covered_total,
                        summary_text=summary_text,
                        summary_json=summary_json,
                    )
                )
                await db.commit()
                return

            # 版本被抢走：回滚这次失败的 UPDATE，再看是不是别人已经覆盖到我们的水位之后
            await db.rollback()
            fresh = await self._load_pointer(db, conversation_id)
            if fresh is not None and int(fresh.covered_exchange_id or 0) >= last_covered_id:
                logger.info(
                    "compaction skipped — another writer covered our batch",
                    conversation_id=conversation_id,
                )
                return
            expected_version = int(getattr(fresh, "summary_version", 0) or 0)
            logger.warning(
                "compaction CAS conflict — retrying",
                conversation_id=conversation_id,
                attempt=attempt,
            )
        raise CompactionConflict(conversation_id, COMPACTION_MAX_ATTEMPTS)


def merge_summary_payloads(
    base_payload: ConversationSummaryPayload,
    incoming: ConversationSummaryPayload,
) -> ConversationSummaryPayload:
    """把两份摘要并成一份（列表取并集并去重，文本保留更长的那个）。"""
    merged = base_payload.model_copy(deep=True)
    if len(incoming.summary or "") > len(merged.summary or ""):
        merged.summary = incoming.summary
    if not merged.conversation_goal and incoming.conversation_goal:
        merged.conversation_goal = incoming.conversation_goal
    merged.stable_facts = deduplicate_and_limit(
        list(merged.stable_facts) + list(incoming.stable_facts)
    )
    merged.user_preferences = deduplicate_and_limit(
        list(merged.user_preferences) + list(incoming.user_preferences)
    )
    merged.resolved_points = deduplicate_and_limit(
        list(merged.resolved_points) + list(incoming.resolved_points)
    )
    merged.pending_questions = deduplicate_and_limit(
        list(merged.pending_questions) + list(incoming.pending_questions)
    )
    merged.retrieval_hints = deduplicate_and_limit(
        list(merged.retrieval_hints) + list(incoming.retrieval_hints)
    )
    return merged


# ── 模型润色（可选） ──────────────────────────────────────────────────────────

_SUMMARY_SYSTEM_PROMPT = (
    "You are a helpful assistant that summarizes conversation histories. "
    "Return only a JSON object that keeps every existing field and appends new information "
    "into the matching fields; never drop a fact that is still true."
)


def _render_merge_prompt(existing: ConversationSummaryPayload, batch: list[Any]) -> str:
    """渲染合并模板（独立成函数，单测可只测提示词组装而不碰模型）。"""
    from app.common.jinja import jinja_env

    return jinja_env.get_template("memory_summary.j2").render(
        current_summary=existing.model_dump_json(by_alias=True),
        new_dialogue=TranscriptRenderer.render_compression_transcript(batch),
    )


async def _llm_merge(
    existing: ConversationSummaryPayload, batch: list[Any]
) -> ConversationSummaryPayload | None:
    """让模型把一批轮次并进摘要；任何异常都返回 None 交给规则摘要兜底。"""
    from app.common.llm_client import get_chat_client, llm_breaker

    current = settings
    try:
        prompt = _render_merge_prompt(existing, batch)
    except Exception as exc:  # 模板缺失属部署问题，规则摘要仍能保住上下文
        logger.warning("memory summary template render failed", error=str(exc))
        return None

    client = get_chat_client()
    request: dict[str, Any] = {
        "model": current.llm.model,
        "messages": [
            {"role": "system", "content": _SUMMARY_SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ],
        "temperature": 0.3,
        "max_tokens": current.llm.max_tokens,
        "response_format": {"type": "json_object"},
    }
    try:
        async with llm_breaker():
            try:
                response = await client.chat.completions.create(**request)
            except Exception as exc:  # 部分模型不支持 response_format，退一次再判失败
                logger.warning(
                    "summary merge with response_format failed, retrying", error=str(exc)
                )
                request.pop("response_format", None)
                response = await client.chat.completions.create(**request)
        content = response.choices[0].message.content or ""
        return ConversationSummaryPayload.model_validate_json(content)
    except Exception as exc:  # 模型不可用只降级，不影响摘要推进
        logger.warning("summary merge via model failed, fallback to rules", error=str(exc))
        return None
