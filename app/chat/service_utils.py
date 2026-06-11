"""对话流程内部的小工具：token 估算、问题归一化、超时包装。"""

from __future__ import annotations

import asyncio
import uuid as uuid_mod
from collections.abc import AsyncIterator
from datetime import date
from typing import TYPE_CHECKING

import structlog

if TYPE_CHECKING:
    from app.common.enums import ChatQueryMode

from app.common.exceptions import BaseCode, PipelineRAGBaseException
from app.common.tokens import estimate_cjk_tokens

logger = structlog.get_logger(__name__)


_CHINESE_WEEKDAY = {
    0: "星期一",
    1: "星期二",
    2: "星期三",
    3: "星期四",
    4: "星期五",
    5: "星期六",
    6: "星期日",
}


def _estimate_tokens(text: str) -> int:
    """兼容入口：实现已下沉到 app.common.tokens（chat 域不再是它的主人）。

    保留这个名字是因为历史调用点较多；新代码请直接用 estimate_cjk_tokens。
    """
    return estimate_cjk_tokens(text)


def _format_current_date(d: date) -> str:
    # 形参放宽到 date：调用方传的是 date.today()，strftime/weekday 两者皆可
    return f"{d.strftime('%Y-%m-%d')}（{_CHINESE_WEEKDAY[d.weekday()]}）"


def _normalize_question(question: str | None) -> str:
    if question is None or not question.strip():
        raise PipelineRAGBaseException(BaseCode.BAD_REQUEST, "question 不能为空")
    return question.strip()


def _normalize_conversation_id(conversation_id: str | None) -> str:
    if conversation_id and conversation_id.strip():
        return conversation_id.strip()
    return uuid_mod.uuid4().hex


def _build_error_message(error: BaseException) -> str:
    current: BaseException | None = error
    while current is not None:
        if hasattr(current, "status_code") and hasattr(current, "response_body"):
            body = getattr(current, "response_body", None) or ""
            if body.strip():
                return f"{getattr(current, 'status_code', '')} from {getattr(current, 'request_method', '')} {getattr(current, 'request_url', '')} | responseBody={body}"
            return str(current)
        current = current.__cause__
    return str(error) if str(error) else type(error).__name__


def _parse_required_chat_mode(value: str | None) -> ChatQueryMode:
    from app.common.enums import normalize_chat_mode

    if not value or not value.strip() or value.strip().upper() == "ALL":
        raise PipelineRAGBaseException(BaseCode.BAD_REQUEST, "chatMode 不能为空")
    try:
        return normalize_chat_mode(value)
    except ValueError:
        raise PipelineRAGBaseException(BaseCode.BAD_REQUEST, f"chatMode 非法: {value}") from None


class StreamChunkTimeoutError(Exception):
    """流式生成单个 chunk 超时（空闲超时）。

    抛出以触发失败收尾（ERROR + DONE + turn_status=失败），
    避免静默截断后被记为成功轮次。
    """


async def _async_generator_with_timeout(
    gen: AsyncIterator[str], timeout: int
) -> AsyncIterator[str]:
    try:
        while True:
            yield await asyncio.wait_for(anext(gen), timeout=timeout)
    except StopAsyncIteration:
        return
    except TimeoutError as e:
        logger.warning("generator chunk timed out, aborting stream")
        raise StreamChunkTimeoutError(f"流式生成超时（{timeout}s 内无输出），已中断") from e
