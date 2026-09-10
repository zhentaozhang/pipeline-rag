"""T19-2：Agent 执行必须有整体墙钟上限。

审查证据（实施前）：
- app/executors/agent.py 的 `graph.astream(...)` 未包任何整体超时；
- app/chat/service_utils.py:89-99 的超时是 **per-chunk**（两个事件之间的间隔），
  只要 Agent 持续有输出（或持续慢速产出），整轮可以无限期占住 Redis 租约与 SSE 连接；
- `astream` 也未传 `recursion_limit`，循环上限依赖 LangGraph 默认值而非显式配置。

契约：超过 `agent.run_timeout_seconds` 时，向用户发一条明确的 ERROR 事件并结束本轮，
而不是让连接静默挂住；`recursion_limit` 必须显式下传。
"""

from __future__ import annotations

import asyncio
import types

import pytest

from app.chat.task_info import ChatTaskInfo
from app.common.enums import ExecutionMode
from app.common.sse import SSEEventType
from app.contracts import ExecutionPlan
from app.executors import agent as agent_module
from app.executors.agent import ReactAgentExecutor


class _HangingGraph:
    """永不产出事件的图：模拟"模型/工具卡住"的最坏情况。"""

    def __init__(self) -> None:
        self.configs: list[dict | None] = []

    async def astream(self, state, stream_mode="updates", config=None):
        self.configs.append(config)
        await asyncio.sleep(30)
        yield {}  # pragma: no cover — 不会到达


class _TextGraph:
    def __init__(self) -> None:
        self.configs: list[dict | None] = []

    async def astream(self, state, stream_mode="updates", config=None):
        self.configs.append(config)
        msg = types.SimpleNamespace(content="最终答案", tool_calls=None)
        yield {"agent": {"messages": [msg], "model_call_count": 1}}


def _install_graph(monkeypatch: pytest.MonkeyPatch, graph) -> None:
    import app.agent.graph as graph_module

    workflow = types.SimpleNamespace(compile=lambda: graph)
    monkeypatch.setattr(graph_module, "build_react_graph", lambda: workflow)


def _patch_settings(monkeypatch: pytest.MonkeyPatch, *, timeout: float, limit: int) -> None:
    fake = types.SimpleNamespace(
        agent=types.SimpleNamespace(run_timeout_seconds=timeout, recursion_limit=limit),
    )
    monkeypatch.setattr(agent_module, "settings", fake)


def _plan() -> ExecutionPlan:
    return ExecutionPlan(
        mode=ExecutionMode.REACT_AGENT,
        original_question="帮我看下手册",
        rewritten_question="帮我看下手册",
        agent_question="帮我看下手册",
    )


async def test_hanging_graph_is_cut_off_by_run_timeout(monkeypatch) -> None:
    graph = _HangingGraph()
    _install_graph(monkeypatch, graph)
    _patch_settings(monkeypatch, timeout=0.2, limit=7)

    executor = ReactAgentExecutor(db=None, task=ChatTaskInfo(conversation_id="c-1", question="q"))
    events = [e async for e in executor.execute(_plan())]

    joined = "".join(events)
    assert "超时" in joined
    assert SSEEventType.ERROR in joined
    # 必须显式下传 recursion_limit，不能依赖框架默认值
    assert graph.configs == [{"recursion_limit": 7}]


async def test_normal_completion_passes_recursion_limit(monkeypatch) -> None:
    graph = _TextGraph()
    _install_graph(monkeypatch, graph)
    _patch_settings(monkeypatch, timeout=5.0, limit=11)

    executor = ReactAgentExecutor(db=None, task=ChatTaskInfo(conversation_id="c-1", question="q"))
    events = [e async for e in executor.execute(_plan())]

    assert any("最终答案" in e for e in events)
    assert graph.configs == [{"recursion_limit": 11}]
