"""多实例运行环境探测：启动时向 Redis 注册实例并探测其他活跃实例，只观测不阻断。

各能力的跨实例保障矩阵见 docs/engineering-notes.md「app/infra/singleton_guard.py」。
"""

from __future__ import annotations

import os
import socket
import time
from typing import Any

import structlog

logger = structlog.get_logger(__name__)

_INSTANCE_KEY_PREFIX = "pipeline_rag:app:instance"
_HEARTBEAT_TTL_S = 120


def _instance_id() -> str:
    """当前实例唯一标识：hostname + pid"""
    return f"{socket.gethostname()}:{os.getpid()}"


async def register_and_detect_conflicts(redis: Any) -> tuple[str, bool]:
    """注册当前实例并检测多实例冲突。

    返回 (instance_id, has_conflict)：has_conflict=True 表示已存在其他活跃实例。
    注册项带 TTL 心跳，进程退出/崩溃后自动过期（最多残留 120s）。
    """
    instance_id = _instance_id()
    key = f"{_INSTANCE_KEY_PREFIX}:{instance_id}"
    try:
        await redis.set(key, str(time.time()), ex=_HEARTBEAT_TTL_S)
        # 检测其他活跃实例（同前缀、非自身）
        other_keys = []
        async for k in redis.scan_iter(f"{_INSTANCE_KEY_PREFIX}:*"):
            if k != key:
                other_keys.append(k)
        if other_keys:
            logger.info(
                "multiple instances or workers detected; session isolation relies on redis lease locks, cross-instance cancellation on redis pub/sub broadcast",
                instance=instance_id,
                other_instances=[str(k) for k in other_keys],
            )
            return instance_id, True
        return instance_id, False
    except Exception:
        logger.warning(
            "singleton guard check failed (redis unavailable), cannot verify single-instance constraint",
            exc_info=True,
        )
        return instance_id, False
