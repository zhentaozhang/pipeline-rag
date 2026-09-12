"""会话记忆的持久化门面：加载、快照查询、人工编辑、重建与删除。

读走窗口与快照（app/chat/history.py），构建走压缩器（app/chat/compaction.py）；
本模块只做事务编排与对外形状，不决定「记什么」。
"""

import contextlib
import json
from typing import Any

import structlog
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.chat.history import MemoryContext
from app.chat.memory_policy import MemoryStrategy, create_memory_strategy
from app.db.models.conversation import ConversationMemory

logger = structlog.get_logger(__name__)


class PersistentConversationMemoryService:
    """统一记忆服务 — 封装策略模式提供的各操作"""

    def __init__(self, db: AsyncSession, strategy_name: str | None = None):
        self.db = db
        self._strategy_name = strategy_name
        self._cached_strategies: dict[str, MemoryStrategy] = {}
        self._strategy = (
            create_memory_strategy(strategy_name) if strategy_name else create_memory_strategy()
        )

    async def _get_strategy_for_conversation(self, conversation_id: str) -> MemoryStrategy:
        if self._strategy_name:
            return self._strategy
        if conversation_id in self._cached_strategies:
            return self._cached_strategies[conversation_id]
        strategy: MemoryStrategy = self._strategy
        try:
            from app.db.models.conversation import ConversationSession

            stmt = select(ConversationSession.memory_strategy).where(
                ConversationSession.conversation_id == conversation_id
            )
            res = await self.db.execute(stmt)
            strat_val = res.scalar_one_or_none()
            if strat_val and isinstance(strat_val, str) and strat_val.strip():
                strategy = create_memory_strategy(strat_val.strip())
        except Exception as e:
            logger.debug(
                "failed to query conversation session strategy, using default",
                conversation_id=conversation_id,
                error=str(e),
            )
        self._cached_strategies[conversation_id] = strategy
        return strategy

    async def load(self, conversation_id: str) -> MemoryContext:
        strategy = await self._get_strategy_for_conversation(conversation_id)
        return await strategy.load(conversation_id, self.db)

    async def save(
        self, conversation_id: str, question: str, answer: str, exchange_id: int
    ) -> None:
        try:
            strategy = await self._get_strategy_for_conversation(conversation_id)
            await strategy.save(
                conversation_id=conversation_id,
                question=question,
                answer=answer,
                db=self.db,
                exchange_id=exchange_id,
            )
        except Exception as e:
            logger.exception(
                "memory strategy save failed", conversation_id=conversation_id, error=str(e)
            )
            raise

    async def rebuild_summary(self, conversation_id: str) -> None:
        """从头重建摘要：先清指针（不提交），再用全量轮次压出一版新快照。

        指针是派生视图，可以被重建；快照表 append-only，旧版本仍可对照。
        两步同一事务：压缩失败即 rollback，旧指针原样保留。
        """
        from app.chat.compaction import ConversationCompactor

        await self._delete_memory_uncommitted(conversation_id)
        try:
            await ConversationCompactor().compact(conversation_id, self.db)
            await self.db.commit()
        except Exception:
            with contextlib.suppress(Exception):
                await self.db.rollback()
            logger.exception(
                "summary rebuild failed, rolled back to previous summary",
                conversation_id=conversation_id,
            )
            raise

    async def _delete_memory_uncommitted(self, conversation_id: str) -> None:
        """删除摘要但**不提交** —— 供 rebuild_summary 与重建写入组成同一事务。"""
        await self.db.execute(
            delete(ConversationMemory).where(ConversationMemory.conversation_id == conversation_id)
        )

    async def _load_memory_row(self, conversation_id: str) -> ConversationMemory | None:
        stmt = select(ConversationMemory).where(
            ConversationMemory.conversation_id == conversation_id
        )
        result = await self.db.execute(stmt)
        return result.scalar_one_or_none()

    @staticmethod
    def _parse_payload(summary_json: str | None) -> dict[str, Any] | None:
        """解析结构化摘要；解析失败返回 None（前端此时只能看到纯文本摘要）。"""
        if not summary_json:
            return None
        from app.chat.history import ConversationSummaryPayload

        try:
            payload = ConversationSummaryPayload.model_validate_json(summary_json)
        except Exception:  # 历史摘要 JSON 可能来自旧版本，解析失败按无摘要处理
            return None
        return payload.model_dump(by_alias=True, exclude_none=True)

    async def get_snapshot(self, conversation_id: str) -> dict[str, Any] | None:
        """读取记忆快照（记忆治理：展示 / 编辑前读取）。无记忆时返回 None。"""
        memory = await self._load_memory_row(conversation_id)
        if memory is None:
            return None
        return {
            "summary": memory.summary_text or "",
            "payload": self._parse_payload(memory.summary_json),
            "coveredExchangeId": memory.covered_exchange_id,
            "coveredExchangeCount": memory.covered_exchange_count,
            "compressionCount": memory.compression_count,
            "summaryVersion": memory.summary_version,
            "updatedAt": memory.updated_at.isoformat() if memory.updated_at else None,
        }

    async def update_summary_text(self, conversation_id: str, text: str) -> dict[str, Any] | None:
        """手工编辑长期摘要（记忆治理）。无记忆记录时返回 None。

        - summary_text 与 summary_json 里的 summary 字段同步改：load() 在 payload 解析成功时
          以 payload 为准，只改一处会让展示文本与注入文本不一致。
        - summary_version +1：并发压缩靠该版本做 CAS，bump 后压缩必须重试，而不是静默
          覆盖掉人工编辑。
        """
        memory = await self._load_memory_row(conversation_id)
        if memory is None:
            return None
        payload: dict[str, Any] = {}
        if memory.summary_json:
            with contextlib.suppress(Exception):
                parsed = json.loads(memory.summary_json)
                if isinstance(parsed, dict):
                    payload = parsed
        payload["summary"] = text
        memory.summary_text = text
        memory.summary_json = json.dumps(payload, ensure_ascii=False)
        memory.summary_version = (memory.summary_version or 0) + 1
        await self.db.commit()
        logger.info(
            "memory summary edited manually",
            conversation_id=conversation_id,
            summary_version=memory.summary_version,
        )
        return await self.get_snapshot(conversation_id)

    async def delete_all(self, conversation_id: str) -> dict[str, int]:
        """清除会话记忆：长期摘要 + 事实记忆（用户可见的「删除记忆」）。"""
        result = await self.db.execute(
            delete(ConversationMemory).where(ConversationMemory.conversation_id == conversation_id)
        )
        await self.db.commit()
        summary_deleted = int(getattr(result, "rowcount", 0) or 0)
        facts_deleted = 0
        try:
            from app.memory.facts import FactMemoryStore

            facts_deleted = await FactMemoryStore().delete_by_conversation(conversation_id)
        except Exception as e:
            # 事实记忆清理失败不应让「删除摘要」整体失败：摘要已提交删除，这里只告警
            logger.warning(
                "fact memory delete failed", conversation_id=conversation_id, error=str(e)
            )
        logger.info(
            "memory deleted",
            conversation_id=conversation_id,
            summary_deleted=summary_deleted,
            facts_deleted=facts_deleted,
        )
        return {"summary_deleted": summary_deleted, "facts_deleted": facts_deleted}

    async def get_summary(self, conversation_id: str) -> str:
        stmt = select(ConversationMemory).where(
            ConversationMemory.conversation_id == conversation_id
        )
        result = await self.db.execute(stmt)
        memory = result.scalar_one_or_none()
        return (memory.summary_text or "") if memory else ""

    async def delete_memory(self, conversation_id: str) -> None:
        await self.db.execute(
            delete(ConversationMemory).where(ConversationMemory.conversation_id == conversation_id)
        )
        await self.db.commit()
