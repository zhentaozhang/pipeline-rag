"""P0-4：僵尸轮次回收器。

背景：start_exchange 在轮次开始即写 turn_status=TURN_RUNNING，只有 finalize_stream
才会把它推进到 COMPLETED/FAILED/STOPPED。进程被 kill、worker 崩溃、或 finalize
自身抛错时，这行会永久停留在 RUNNING —— 表现为前端「一直在生成」、会话被误判为
执行中、以及 memory 压缩把该轮当成未完成而反复跳过。

本模块提供唯一的收口点：把「RUNNING 且创建时间早于阈值」的轮次判定为 FAILED。
阈值取 MEMORY_STUCK_TURN_TIMEOUT_MINUTES（默认 30 分钟），必须显著大于单轮
最长执行时间（SSE 缓冲 TTL 180s + 执行器超时），否则会误杀活着的长任务。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import structlog
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.chat.memory import TURN_FAILED, TURN_RUNNING

logger = structlog.get_logger(__name__)

_REAP_ERROR_MESSAGE = "turn reaped: no finalize within timeout"


async def reap_stuck_turns(
    db: AsyncSession,
    *,
    older_than_minutes: int = 30,
    now: datetime | None = None,
) -> int:
    """把超时仍处于 RUNNING 的轮次标记为 FAILED，返回被回收的行数。

    只做状态收敛，不删除任何数据：用户仍能看到问题与已产出的部分答案。
    """
    from app.db.models.conversation import ConversationExchange

    reference = now or datetime.now(UTC).replace(tzinfo=None)
    cutoff = reference - timedelta(minutes=max(older_than_minutes, 1))

    result = await db.execute(
        update(ConversationExchange)
        .where(
            ConversationExchange.turn_status == TURN_RUNNING,
            ConversationExchange.created_at < cutoff,
        )
        .values(turn_status=TURN_FAILED, error_message=_REAP_ERROR_MESSAGE)
    )
    await db.commit()

    reaped = result.rowcount or 0
    if reaped:
        logger.warning(
            "stuck turns reaped",
            reaped=reaped,
            older_than_minutes=older_than_minutes,
            cutoff=cutoff.isoformat(),
        )
    return reaped
