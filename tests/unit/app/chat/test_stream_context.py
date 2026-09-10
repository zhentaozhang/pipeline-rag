"""execute_stream 的输入契约：StreamContext 必填 task，字段有默认值且类型明确。"""

import dataclasses

import pytest

from app.chat.service_executor import StreamContext, execute_stream
from app.chat.task_info import ChatTaskInfo


def _task() -> ChatTaskInfo:
    return ChatTaskInfo(conversation_id="c1", question="q")


def test_stream_context_requires_task_only():
    """除 task 外全部有默认值：调用方不必为没用到的字段编值。"""
    ctx = StreamContext(task=_task())
    assert ctx.conversation_id == ""
    assert ctx.temp_exchange_id == 0
    assert ctx.db is None
    assert ctx.get_session is None


def test_stream_context_is_slots_dataclass():
    """slots=True：字段集合固定，拼错字段名直接 AttributeError 而不是静默新增。"""
    assert dataclasses.is_dataclass(StreamContext)
    with pytest.raises(AttributeError):
        StreamContext(task=_task()).no_such_field = 1  # type: ignore[attr-defined]


def test_stream_context_carries_all_runtime_dependencies():
    """运行时依赖字段一个都不能少：漏一个就等于该阶段拿不到 session/租约。"""
    names = {f.name for f in dataclasses.fields(StreamContext)}
    assert names == {
        "task",
        "conversation_id",
        "temp_exchange_id",
        "question",
        "request",
        "chat_mode",
        "current_date_text",
        "memory_service",
        "archive_store",
        "session",
        "lease_mgr",
        "state",
        "trace_id",
        "get_session",
        "db",
    }


def test_execute_stream_takes_single_context_argument():
    """签名只收一个参数：防止有人又往 execute_stream 上加裸关键字参数。"""
    import inspect

    sig = inspect.signature(execute_stream)
    assert list(sig.parameters) == ["ctx"]
    hint = sig.parameters["ctx"].annotation
    assert hint is StreamContext or getattr(hint, "__name__", "") == "StreamContext"
