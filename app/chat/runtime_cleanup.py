"""一轮对话的运行时资源收尾：注册表注销 + 会话租约释放（幂等、永不抛）。"""

from __future__ import annotations

from typing import Any

import structlog

from app.chat.task_info import ChatRuntimeRegistry

logger = structlog.get_logger(__name__)


async def release_runtime(
    task: Any,
    conversation_id: str,
    lease_mgr: Any,
    acquired: bool,
) -> None:
    """注销运行时任务并释放会话租约。幂等，且任何异常都不向外传播。"""
    if task is not None:
        try:
            ChatRuntimeRegistry.unregister(conversation_id, task)
        except Exception:  # pragma: no cover - 注销本身不应失败
            logger.exception("runtime unregister failed", conversation_id=conversation_id)

    if not acquired or lease_mgr is None:
        return
    try:
        await lease_mgr.release()
    except Exception:
        logger.exception("lease release failed", conversation_id=conversation_id)
