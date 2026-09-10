"""T19-3：AGENT_SYSTEM_PROMPT 必须真正生效。

审查证据（实施前）：
- `app/config/pipeline.py` 的 `AgentSettings.system_prompt`（`AGENT_SYSTEM_PROMPT`）
  声明了但全仓零读取点：`app/executors/agent.py` 直接
  `jinja_env.get_template("agent_system.j2").render(...)`，模板里也没有覆盖位；
- 配置契约测试此前也漏判——`re.search(r"\\b" + field_name + r"\\b", blob)` 命中的是
  `app/executors/rag.py:381,388,462` 的 `prompt_result.system_prompt`（不同对象）。

契约：设置了 `AGENT_SYSTEM_PROMPT` 时，它必须出现在发给模型的 SystemMessage 里，
并且声明其优先级高于模板内置的通用说明；未设置时不产生任何空段落。
"""

from __future__ import annotations

import types

import pytest
from langchain_core.messages import HumanMessage, SystemMessage

from app.chat.task_info import ChatTaskInfo
from app.common.enums import ExecutionMode
from app.contracts import ExecutionPlan
from app.executors import agent as agent_module
from app.executors.agent import ReactAgentExecutor


class _CapturingGraph:
    """记录下发给模型的 messages，然后直接产出一条最终答案。"""

    def __init__(self) -> None:
        self.states: list[dict] = []

    async def astream(self, state, stream_mode="updates", config=None):
        self.states.append(state)
        msg = types.SimpleNamespace(content="最终答案", tool_calls=None)
        yield {"agent": {"messages": [msg], "model_call_count": 1}}


def _install(monkeypatch: pytest.MonkeyPatch, *, system_prompt: str) -> _CapturingGraph:
    import app.agent.graph as graph_module

    graph = _CapturingGraph()
    workflow = types.SimpleNamespace(compile=lambda: graph)
    monkeypatch.setattr(graph_module, "build_react_graph", lambda: workflow)
    monkeypatch.setattr(
        agent_module,
        "settings",
        types.SimpleNamespace(
            agent=types.SimpleNamespace(
                run_timeout_seconds=5.0,
                recursion_limit=10,
                system_prompt=system_prompt,
            )
        ),
    )
    # SkillRegistry 会去扫磁盘上的 skills 目录，这里不关心
    from app.mcp.skill_registry import SkillRegistry

    monkeypatch.setattr(SkillRegistry, "discover", classmethod(lambda cls: None))
    monkeypatch.setattr(SkillRegistry, "get_system_prompts", classmethod(lambda cls: ""))
    return graph


def _plan() -> ExecutionPlan:
    return ExecutionPlan(
        mode=ExecutionMode.REACT_AGENT,
        original_question="帮我看下手册",
        rewritten_question="帮我看下手册",
        agent_question="帮我看下手册",
    )


def _system_message(graph: _CapturingGraph) -> str:
    messages = graph.states[0]["messages"]
    assert isinstance(messages[0], SystemMessage)
    assert isinstance(messages[1], HumanMessage)
    return messages[0].content


@pytest.mark.asyncio
async def test_custom_prompt_is_injected_and_declared_authoritative(monkeypatch) -> None:
    graph = _install(monkeypatch, system_prompt="回答一律使用繁体中文，且不得调用联网搜索。")

    executor = ReactAgentExecutor(db=None, task=ChatTaskInfo(conversation_id="c-1", question="q"))
    _ = [e async for e in executor.execute(_plan())]

    prompt = _system_message(graph)
    assert "回答一律使用繁体中文，且不得调用联网搜索。" in prompt
    assert "【部署方自定义指令】" in prompt
    # 必须明确优先级，否则和下面的通用说明冲突时模型无所适从
    assert "以自定义指令为准" in prompt
    # 自定义段必须排在通用说明之前
    assert prompt.index("【部署方自定义指令】") < prompt.index("系统时间信息")


@pytest.mark.asyncio
async def test_custom_prompt_strips_surrounding_whitespace(monkeypatch) -> None:
    graph = _install(monkeypatch, system_prompt="  \n 只回答“是”或“否”。 \n\t ")

    executor = ReactAgentExecutor(db=None, task=ChatTaskInfo(conversation_id="c-1", question="q"))
    _ = [e async for e in executor.execute(_plan())]

    assert "只回答“是”或“否”。" in _system_message(graph)


@pytest.mark.asyncio
@pytest.mark.parametrize("empty", ["", "   ", "\n\t "])
async def test_blank_prompt_emits_no_section(monkeypatch, empty: str) -> None:
    graph = _install(monkeypatch, system_prompt=empty)

    executor = ReactAgentExecutor(db=None, task=ChatTaskInfo(conversation_id="c-1", question="q"))
    _ = [e async for e in executor.execute(_plan())]

    prompt = _system_message(graph)
    assert "【部署方自定义指令】" not in prompt
    # 模板其余部分照常渲染
    assert "系统时间信息" in prompt


@pytest.mark.asyncio
async def test_missing_attribute_falls_back_to_template(monkeypatch) -> None:
    """AgentSettings 若被替换成没有 system_prompt 的对象，不能让执行崩掉。"""
    import app.agent.graph as graph_module

    graph = _CapturingGraph()
    workflow = types.SimpleNamespace(compile=lambda: graph)
    monkeypatch.setattr(graph_module, "build_react_graph", lambda: workflow)
    monkeypatch.setattr(
        agent_module,
        "settings",
        types.SimpleNamespace(
            agent=types.SimpleNamespace(run_timeout_seconds=5.0, recursion_limit=10)
        ),
    )
    from app.mcp.skill_registry import SkillRegistry

    monkeypatch.setattr(SkillRegistry, "discover", classmethod(lambda cls: None))
    monkeypatch.setattr(SkillRegistry, "get_system_prompts", classmethod(lambda cls: ""))

    executor = ReactAgentExecutor(db=None, task=ChatTaskInfo(conversation_id="c-1", question="q"))
    _ = [e async for e in executor.execute(_plan())]

    assert "【部署方自定义指令】" not in _system_message(graph)
