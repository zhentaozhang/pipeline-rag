"""对话流式执行的三个外围阶段：事实记忆注入、SSE 逐块解析、引用核验。

只读写传入的 task/state/plan，不持有连接；拆出的判据见
docs/engineering-notes.md「app/chat/stream_inspector.py」。
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import structlog

from app.common.sse import SSEEventType

if TYPE_CHECKING:
    from app.chat.task_info import ChatTaskInfo

logger = structlog.get_logger(__name__)

__all__ = ["inspect_chunk", "consume_usage_metadata"]


def inspect_chunk(chunk: str, *, task: ChatTaskInfo, state: Any) -> str | None:
    """解析单个 SSE 块，累积正文 / 清理信号 / 错误信息，返回事件类型。

    只做"看"，不发事件：是否需要向客户端补发状态由生成器决定。返回类型是为了
    让调用方判断"这一块是正文"从而记录首字时间，不必再反序列化一次。
    """
    try:
        data = json.loads(chunk.removeprefix("data: ").strip())
        ev_type = data.get("type")
        if ev_type == "text":
            content = data.get("content", "")
            if isinstance(content, dict):
                content = content.get("content", "")
            state.full_answer.append(str(content))
        elif ev_type in (SSEEventType.CLEAR_ANSWER, SSEEventType.REVIEW):
            state.full_answer.clear()
        elif ev_type == SSEEventType.ERROR:
            err_content = data.get("content", "")
            if isinstance(err_content, dict):
                err_content = err_content.get("content", "")
            state.last_error_message = str(err_content)
            state.turn_failed = True
            state.full_answer.clear()
            if err_content:
                state.full_answer.append(str(err_content))
        return str(ev_type) if ev_type is not None else None
    except Exception as e:
        logger.warning("failed to parse text chunk", chunk=chunk[:80], error=str(e), exc_info=True)
        return None


def consume_usage_metadata(chunk: str, *, task: ChatTaskInfo) -> None:
    """块里带 usage_metadata 时累加 token 用量。

    先做子串预筛再 json.loads：绝大多数块不含 usage，全量反序列化是纯浪费。
    """
    if '"usage_metadata"' not in chunk:
        return
    try:
        data = json.loads(chunk.removeprefix("data: ").strip())
        if "usage_metadata" in data:
            usage = data["usage_metadata"]
            # input_token_details.cache_read 是 LangChain usage_metadata 的命中字段
            details = usage.get("input_token_details") or {}
            task.add_token_usage(
                usage.get("input_tokens", 0),
                usage.get("output_tokens", 0),
                details.get("cache_read", 0) or 0,
            )
    except Exception as e:
        logger.warning("failed to parse usage chunk", chunk=chunk[:80], error=str(e), exc_info=True)
