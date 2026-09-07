"""对话响应缓存：命中时跳过编排/检索/生成，直接回放最终答案与引用。

仅缓存无历史上下文的 RETRIEVAL 类问答；安全边界见
docs/engineering-notes.md「app/chat/response_cache.py」。
"""

from __future__ import annotations

import contextlib
import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

import structlog
from prometheus_client import Counter

from app.common.enums import ChatQueryMode, chat_mode_label
from app.config import get_settings
from app.infra.redis_lease import get_redis

logger = structlog.get_logger(__name__)

_KEY_PREFIX = "pipeline_rag:chat:cache"
_CACHEABLE_MODES = {"auto", "retrieval"}

# ── 指标 ─────────────────────────────────────────────────────────
# P0-13：store() 曾经"恒跳过"，而跳过是完全静默的——缓存只读不写很久都没被发现。
# 每一次跳过都按原因记账，便于排查"为什么没写进去"。
_STORE_SKIPPED = Counter(
    "chat_response_cache_store_skipped_total",
    "响应缓存写入被跳过的次数（按原因）",
    ["reason"],
)


def _record_store_skip(reason: str, **context: Any) -> None:
    """记录 store() 的跳过原因（指标 + 日志），跳过必须可见。"""
    with contextlib.suppress(Exception):
        _STORE_SKIPPED.labels(reason=reason).inc()
    logger.info("chat response cache store skipped", reason=reason, **context)


@dataclass
class CacheHit:
    events: list[str] = field(default_factory=list)  # 原始 SSE 行（含 done）
    answer: str = ""


def _normalize_question(question: str) -> str:
    # 去全部空白 + 小写：语义相同的不同空格写法命中同一缓存键
    return "".join(question.lower().split())


def build_cache_key(
    question: str,
    chat_mode: ChatQueryMode | str,
    doc_ids: list[str],
    tenant_id: str = "default",
) -> str:
    """缓存键：规范化问题 + 规范化模式 + 文档集（跨会话复用）。

    ChatQueryMode 是 IntEnum；若直接 f-string 会写入数字标签，且与 str 标签
    的缓存键不一致。先统一转为 ``auto`` / ``retrieval`` / ``open_chat``。
    """
    mode = chat_mode_label(chat_mode)
    tenant = (tenant_id or "default").strip() or "default"
    raw = f"{tenant}|{_normalize_question(question)}|{mode}|{','.join(sorted(doc_ids))}"
    digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()
    return f"{_KEY_PREFIX}:{digest}"


def is_cacheable(chat_mode: ChatQueryMode | str, has_history: bool) -> bool:
    """仅确定性问答且无历史上下文时可缓存。"""
    mode = chat_mode_label(chat_mode)
    return mode in _CACHEABLE_MODES and not has_history


async def has_history(
    db: Any, conversation_id: str, exclude_exchange_id: int | None = None
) -> bool:
    """会话是否有历史上下文（可排除本轮 exchange）。

    以「是否存在任何历史 exchange」为准而非摘要非空；exclude_exchange_id 用于排除本轮，
    否则恒为 True。理由见 docs/engineering-notes.md「app/chat/response_cache.py」。"""
    from sqlalchemy import select

    from app.db.models.conversation import ConversationExchange

    stmt = select(ConversationExchange.id).where(
        ConversationExchange.conversation_id == conversation_id
    )
    if exclude_exchange_id is not None:
        stmt = stmt.where(ConversationExchange.id != exclude_exchange_id)
    result = await db.execute(stmt.limit(1))
    return result.first() is not None


async def latest_exchange_id(db: Any, conversation_id: str) -> int | None:
    """该会话最新一轮 exchange 的 id（写缓存时它就是「本轮」）。"""
    from sqlalchemy import select

    from app.db.models.conversation import ConversationExchange

    result = await db.execute(
        select(ConversationExchange.id)
        .where(ConversationExchange.conversation_id == conversation_id)
        .order_by(ConversationExchange.id.desc())
        .limit(1)
    )
    row = result.first()
    return None if row is None else int(row[0])


async def _has_prior_history(db: Any, conversation_id: str, exchange_id: int | None = None) -> bool:
    """本轮之前是否已有历史（排除当前轮 exchange 后再判）。"""
    current = (
        exchange_id if exchange_id is not None else await latest_exchange_id(db, conversation_id)
    )
    if current is None:
        return False
    return await has_history(db, conversation_id, exclude_exchange_id=current)


async def lookup(
    db: Any,
    conversation_id: str,
    question: str,
    chat_mode: str,
    doc_ids: list[str],
    tenant_id: str = "default",
) -> CacheHit | None:
    """缓存查询：命中返回可回放事件；否则 None。Redis 异常静默降级（不阻断）"""
    if not is_cacheable(chat_mode, await has_history(db, conversation_id)):
        return None
    try:
        key = build_cache_key(question, chat_mode, doc_ids, tenant_id=tenant_id)
        raw = await get_redis().get(key)
        if not raw:
            return None
        payload = json.loads(str(raw))
        events = payload.get("events") or []
        answer = payload.get("answer") or ""
        if not events:
            return None
        logger.info("chat response cache hit", key=key, events=len(events))
        return CacheHit(events=events, answer=answer)
    except Exception:
        logger.warning("chat response cache lookup failed", exc_info=True)
        return None


async def store(
    db: Any,
    conversation_id: str,
    question: str,
    chat_mode: str,
    doc_ids: list[str],
    events: list[str],
    answer: str,
    tenant_id: str = "default",
    exchange_id: int | None = None,
) -> None:
    """写入缓存（仅确定性问答 + 本轮之前无历史 + 非失败/停止轮）

    P0-13：原先用 has_history 判「已有任何 exchange 行」，但本轮 exchange 在生成前
    就已落库 ⇒ 恒为 True ⇒ 缓存只读不写。现在只按模式过滤，历史判定改为
    「排除本轮 exchange 之后是否还有历史」（见 _has_prior_history）。
    """
    try:
        # 模式不可缓存时直接短路，不必查库（跳过原因要可见，否则再次静默）
        if not is_cacheable(chat_mode, has_history=False):
            _record_store_skip("mode_not_cacheable", chat_mode=chat_mode)
            return
        # 先做一次既有语义的廉价判定：完全没有 exchange 行（落库失败/延迟）时不必再查
        if await has_history(db, conversation_id) and await _has_prior_history(
            db, conversation_id, exchange_id
        ):
            _record_store_skip("has_prior_history", conversation_id=conversation_id)
            return
        settings = get_settings().chat_cache
        key = build_cache_key(question, chat_mode, doc_ids, tenant_id=tenant_id)
        payload = json.dumps({"events": events, "answer": answer}, ensure_ascii=False)
        ttl_seconds = settings.ttl_hours * 3600
        redis = get_redis()
        await redis.set(key, payload, ex=ttl_seconds)

        # 维护文档到缓存键的反向映射索引（用于文档变更时精准主动失效）
        if doc_ids:
            for doc_id in doc_ids:
                if doc_id:
                    doc_key = f"{_KEY_PREFIX}:doc_keys:{doc_id}"
                    await redis.sadd(doc_key, key)
                    await redis.expire(doc_key, ttl_seconds)
        else:
            all_key = f"{_KEY_PREFIX}:doc_keys:__all__"
            await redis.sadd(all_key, key)
            await redis.expire(all_key, ttl_seconds)

        logger.info("chat response cache stored", key=key, events=len(events), doc_ids=doc_ids)
    except Exception:
        logger.warning("chat response cache store failed", exc_info=True)


async def invalidate_cache(doc_id: str | None = None) -> int:
    """主动失效响应缓存。

    若指定 doc_id，失效包含该文档的缓存及全局缓存；
    若 doc_id 为 None，全量清空所有响应缓存。
    """
    try:
        redis = get_redis()
        deleted = 0
        if doc_id:
            keys_to_del: set[str] = set()
            # 1. 该文档对应的缓存键
            doc_key = f"{_KEY_PREFIX}:doc_keys:{doc_id}"
            keys = await redis.smembers(doc_key)
            if keys:
                keys_to_del.update(k if isinstance(k, str) else k.decode("utf-8") for k in keys)

            # 2. 全库检索的未指定文档缓存键（文档改动可能影响全局搜索结果）
            all_key = f"{_KEY_PREFIX}:doc_keys:__all__"
            all_keys = await redis.smembers(all_key)
            if all_keys:
                keys_to_del.update(k if isinstance(k, str) else k.decode("utf-8") for k in all_keys)

            if keys_to_del:
                await redis.delete(*keys_to_del)
                deleted = len(keys_to_del)

            # 清理反向映射 set
            await redis.delete(doc_key, all_key)
        else:
            # 全量模糊匹配清除（SCAN 结果需分批删除，避免单次 DELETE 参数过多）
            scanned_keys: list[str] = []
            async for k in redis.scan_iter(f"{_KEY_PREFIX}:*"):
                scanned_keys.append(str(k))
            if scanned_keys:
                chunk_size = 500
                for i in range(0, len(scanned_keys), chunk_size):
                    await redis.delete(*scanned_keys[i : i + chunk_size])
                deleted = len(scanned_keys)

        with contextlib.suppress(Exception):
            from app.rag.parent_block import clear_parent_block_cache

            clear_parent_block_cache()

        logger.info("chat response cache invalidated", doc_id=doc_id, count=deleted)
        return deleted
    except Exception:
        logger.warning("chat response cache invalidation failed", doc_id=doc_id, exc_info=True)
        return 0
