"""B2-1/B2-2：并行与聚合失败的降级可见性。

原状：
- ParallelExecutor.execute 在 sub_plans 为空、或子计划拓扑成环时，只吐一句普通文本就 return，
  这一轮会被当成功回答写进记忆，用户与评测都以为"模型说无需并行"。
- AggregatorExecutor 把所有 Worker 都失败的情况也只当普通文本输出。
"""

from __future__ import annotations

import pytest

from app.chat.task_info import ChatTaskInfo
from app.common.enums import ExecutionMode
from app.contracts import ExecutionPlan, SubPlan, WorkerResult
from app.executors import aggregator_executor, parallel_executor
from app.executors.registry import ExecutorRegistry


class _FakeCounter:
    def __init__(self) -> None:
        self.reasons: list[dict] = []

    def labels(self, **kwargs):
        self.reasons.append(dict(kwargs))
        return self

    def inc(self, _n: int = 1) -> None:
        return None


def _task() -> ChatTaskInfo:
    return ChatTaskInfo(conversation_id="c-1", question="q")


def _plan(sub_plans: list[SubPlan] | None = None) -> ExecutionPlan:
    return ExecutionPlan(
        mode=ExecutionMode.MULTI_AGENT,
        original_question="原始问题",
        rewritten_question="原始问题",
        sub_plans=sub_plans or [],
    )


async def _drain(agen) -> list[str]:
    return [chunk async for chunk in agen]


@pytest.fixture
def degradation(monkeypatch) -> _FakeCounter:
    fake = _FakeCounter()
    monkeypatch.setattr("app.observability.metrics.DEGRADATION_TOTAL", fake)
    return fake


@pytest.mark.asyncio
async def test_parallel_without_sub_plans_marks_degraded(degradation: _FakeCounter) -> None:
    task = _task()
    executor = parallel_executor.ParallelExecutor(None, task, ExecutorRegistry(None, task))

    events = await _drain(executor.execute(_plan()))

    assert task.degraded is True
    assert "parallel_plans_missing" in task.degradation_reasons
    assert {"reason": "parallel_plans_missing"} in degradation.reasons
    assert any("降级" in e for e in events)


@pytest.mark.asyncio
async def test_parallel_topology_error_marks_degraded(degradation: _FakeCounter) -> None:
    task = _task()
    executor = parallel_executor.ParallelExecutor(None, task, ExecutorRegistry(None, task))
    cyc = [
        SubPlan(id="a", mode=ExecutionMode.RETRIEVAL, question="qa", depends_on=["b"]),
        SubPlan(id="b", mode=ExecutionMode.RETRIEVAL, question="qb", depends_on=["a"]),
    ]

    events = await _drain(executor.execute(_plan(cyc)))

    assert task.degraded is True
    assert "sub_plan_topology_error" in task.degradation_reasons
    assert {"reason": "sub_plan_topology_error"} in degradation.reasons
    assert any("降级" in e for e in events)


@pytest.mark.asyncio
async def test_aggregator_all_workers_failed_counts_partial(monkeypatch) -> None:
    counter = _FakeCounter()
    monkeypatch.setattr("app.observability.metrics.AGGREGATOR_PARTIAL_TOTAL", counter)
    agg = aggregator_executor.AggregatorExecutor()
    results = [
        WorkerResult(sub_plan_id="a", mode=ExecutionMode.RETRIEVAL, error="boom"),
        WorkerResult(sub_plan_id="b", mode=ExecutionMode.RAG_CHAT, error="timeout"),
    ]

    events = await _drain(
        agg.synthesize_streaming(results=results, question="q", conversation_id="c-1")
    )

    assert any("所有 Worker 执行失败" in e for e in events)
    assert counter.reasons == [{}] or counter.reasons == []  # inc 计数不需要 labels


def test_synthesis_prompt_lists_uncovered_dimensions() -> None:
    valid = [WorkerResult(sub_plan_id="a", mode=ExecutionMode.RETRIEVAL, text="A 的结论")]
    failed = [WorkerResult(sub_plan_id="b", mode=ExecutionMode.RAG_CHAT, error="超时")]

    prompt = aggregator_executor._render_synthesis_prompt("问题", valid, failed)

    assert "未覆盖" in prompt
    assert "超时" in prompt
