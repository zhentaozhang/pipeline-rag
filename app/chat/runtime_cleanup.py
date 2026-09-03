"""一轮对话的运行时资源收尾：注册表 + 会话租约。

背景（docs/backend-pipeline-audit.md 0.1#2）：unregister 与 release 原先写在
finalize_stream 函数末尾，既不在 finally 内，前面又有两处裸 IO（标题查询 / tracer flush），
任一处抛错就会永久跳过释放；而 _renew_loop 会持续续期，使该会话此后永远返回
"该会话当前正在执行中"。

这里收敛成幂等、永不抛出的收尾函数，供 finalize 与 stream 兜底各调用一次。
"""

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