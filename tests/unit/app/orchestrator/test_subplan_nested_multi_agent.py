"""B2-3：子计划不允许嵌套 MULTI_AGENT。

原状：build_sub_plans 接受任意 ExecutionMode，包括 MULTI_AGENT 自己，
于是"并行执行的子任务又是并行执行"会静默退化成一句"无需并行处理。"。
"""

from __future__ import annotations

from app.common.enums import ExecutionMode
from app.orchestrator.subplan import SubPlan, validate_sub_plans


def test_nested_multi_agent_is_rejected() -> None:
    plans = [
        SubPlan(id="1", mode=ExecutionMode.RETRIEVAL, question="q1"),
        SubPlan(id="2", mode=ExecutionMode.MULTI_AGENT, question="q2"),
    ]

    is_valid, errors = validate_sub_plans(plans)

    assert is_valid is False
    assert any("MULTI_AGENT" in e for e in errors)


def test_single_level_multi_agent_plans_are_valid() -> None:
    plans = [
        SubPlan(id="1", mode=ExecutionMode.RETRIEVAL, question="q1"),
        SubPlan(id="2", mode=ExecutionMode.RAG_CHAT, question="q2", depends_on=["1"]),
    ]

    is_valid, errors = validate_sub_plans(plans)

    assert is_valid is True, errors
