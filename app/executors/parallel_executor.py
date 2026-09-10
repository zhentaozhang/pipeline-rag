"""
并行执行器 — 多 Worker 按拓扑依赖分层并行执行（层内 asyncio.gather），
最终由 AggregatorExecutor 综合输出。

层内并行设计：每个 Worker 共享 self.task.references 追加写入（asyncio 单线程安全），
层结束后将本层新增的 refs 按 worker 均分（最终由 _merge_references 去重）。
"""

import asyncio
from collections import defaultdict
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from app.chat.task_info import ChatTaskInfo
from app.common.enums import ExecutionMode
from app.common.sse import SSEEventType
from app.contracts import ExecutionPlan, SubPlan, WorkerResult
from app.executors._labels import mode_label
from app.executors.aggregator_executor import AggregatorExecutor
from app.executors.base import ConversationExecutor

if TYPE_CHECKING:
    from app.executors.registry import ExecutorRegistry

logger = structlog.get_logger(__name__)


def _topological_layers(sub_plans: list[SubPlan]) -> list[list[SubPlan]]:
    plan_map = {sp.id: sp for sp in sub_plans}
    in_degree = {sp.id: len(sp.depends_on) for sp in sub_plans}
    dependents: dict[str, list[str]] = defaultdict(list)
    for sp in sub_plans:
        for dep_id in sp.depends_on:
            dependents[dep_id].append(sp.id)

    layers: list[list[SubPlan]] = []
    queue = [sp.id for sp in sub_plans if in_degree[sp.id] == 0]

    while queue:
        layers.append([plan_map[pid] for pid in queue])
        next_queue = []
        for pid in queue:
            for did in dependents.get(pid, []):
                in_degree[did] -= 1
                if in_degree[did] == 0:
                    next_queue.append(did)
        queue = next_queue

    planned = sum(len(layer) for layer in layers)
    if planned != len(sub_plans):
        raise ValueError(f"子计划存在循环依赖或孤立节点: planned={planned}, total={len(sub_plans)}")
    return layers


class ParallelExecutor(ConversationExecutor):
    """
    并行执行器 — 将 ExecutionPlan.sub_plans 按拓扑依赖分层，
    层内 asyncio.gather 并行执行，最终由 AggregatorExecutor 综合输出。
    """

    mode = ExecutionMode.MULTI_AGENT

    def __init__(
        self, db: AsyncSession | None, task: ChatTaskInfo, registry: "ExecutorRegistry | None"
    ) -> None:
        self.db = db
        self.task = task
        self.registry = registry

    async def execute(self, plan: ExecutionPlan) -> AsyncIterator[str]:
        if not plan.sub_plans:
            # B2-1：这不是"模型认为无需并行"，而是分解失败/被评审全部拒绝。
            # 原状直接当普通回答返回，于是这一轮会被当成功回答写进记忆。
            self._mark_degraded("parallel_plans_missing")
            yield self._emit(
                SSEEventType.TEXT,
                "⚠️ 本轮多源分解未产出可执行子任务，已降级作答（本轮不计入记忆）。",
            )
            return

        conv_id = self.task.conversation_id
        exch_id = self.task.exchange_id

        try:
            layers = _topological_layers(plan.sub_plans)
        except ValueError as e:
            logger.warning("sub_plan_topology_error", error=str(e))
            # B2-1：拓扑成环是执行侧的失败，不是"没有依赖所以不用并行"。
            self._mark_degraded("sub_plan_topology_error")
            yield self._emit(
                SSEEventType.TEXT,
                f"⚠️ 子任务分解存在循环依赖，无法并行执行（降级回答）：{e}",
            )
            return
        yield self._emit(
            SSEEventType.THINKING,
            f"正在并行处理 {len(plan.sub_plans)} 个子任务（共 {len(layers)} 层）…",
        )

        all_results: list[WorkerResult] = []

        for layer_idx, layer in enumerate(layers):
            if self.task.is_cancelled:
                yield self._emit(SSEEventType.STATUS, "⏹ 任务已被用户取消")
                return

            yield self._emit(
                SSEEventType.THINKING, f"第 {layer_idx + 1} 层：{len(layer)} 个 Worker"
            )

            # 层内并行执行（各 Worker 上下文相互隔离，杜绝引用污染）
            layer_results = await asyncio.gather(*[self._run_single(sp) for sp in layer])

            for sp, result in zip(layer, layer_results, strict=True):
                label = mode_label(sp.mode)
                result.sub_plan_id = sp.id

                question_preview = sp.question[:80]
                if result.error:
                    yield self._emit(SSEEventType.THINKING, f"[{label}] 执行失败：{result.error}")
                else:
                    summary = (
                        result.text[:120].replace("\n", " ").strip()
                        if result.text and result.text.strip()
                        else "无返回内容"
                    )
                    yield self._emit(
                        SSEEventType.THINKING, f"[{label}] ✅ {question_preview} → {summary}"
                    )
                all_results.append(result)

        if self.task.is_cancelled:
            yield self._emit(SSEEventType.STATUS, "⏹ 任务已被用户取消")
            return

        yield self._emit(SSEEventType.THINKING, "正在综合多源信息…")

        aggregator = AggregatorExecutor()
        async for chunk in aggregator.synthesize_streaming(
            results=all_results,
            question=plan.original_question,
            conversation_id=conv_id,
            exchange_id=exch_id,
        ):
            yield chunk

        if aggregator.last_refs:
            self.task.references = (
                aggregator.last_refs
            )  # service.py will emit the reference SSE event

    def _mark_degraded(self, reason: str) -> None:
        """B2-1 降级三件套：运行时标记 + 指标 + 用户可见说明（说明由调用方 yield）。"""
        from app.observability.metrics import DEGRADATION_TOTAL

        self.task.mark_degraded(reason)
        DEGRADATION_TOTAL.labels(reason=reason).inc()
        logger.warning("parallel_execution_degraded", reason=reason)

    async def _run_single(self, sp: SubPlan) -> WorkerResult:
        if self.task.is_cancelled:
            return WorkerResult(sub_plan_id=sp.id, mode=sp.mode, error="Task was cancelled")

        # 创建独立的 worker_task 副本，隔离 references 与缓冲，避免层内并行竞争与引用交叉污染
        worker_task = self.task.model_copy(
            update={
                "references": [],
                "answer_buffer": [],
                "thinking_steps": [],
                "used_tools": [],
                "question": sp.question,
            }
        )
        if hasattr(self.task, "_cancel_event"):
            worker_task._cancel_event = self.task._cancel_event

        # 注册表由调用方注入（生产路径）；未注入时（测试/独立使用）惰性构造，
        # 保持依赖方向只有 registry → parallel_executor 一条。
        if self.registry is not None:
            worker_registry = self.registry.for_task(worker_task)
        else:
            from app.executors.registry import ExecutorRegistry

            worker_registry = ExecutorRegistry(self.db, worker_task)
        executor = worker_registry.get(sp.mode)
        worker_plan = ExecutionPlan(
            mode=sp.mode,
            original_question=sp.question,
            rewritten_question=sp.question,
            sub_questions=sp.sub_questions,
            retrieval_document_ids=sp.doc_ids,
        )
        try:
            result = await executor.execute_structured(worker_plan)
            # 若 result.references 未携带但 worker_task.references 中有内容，补齐之
            if not result.references and worker_task.references:
                result.references = list(worker_task.references)

            # 原子合并 token 用量至主 task
            if hasattr(self.task, "_lock") and self.task._lock:
                with self.task._lock:
                    self.task.tokens_used += worker_task.tokens_used
                    self.task.prompt_tokens += worker_task.prompt_tokens
                    self.task.completion_tokens += worker_task.completion_tokens
                    self.task.total_tokens += worker_task.total_tokens
                    self.task.model_call_count += worker_task.model_call_count
            return result
        except Exception as e:
            logger.exception("worker_failed", sub_plan_id=sp.id, mode=sp.mode)
            return WorkerResult(sub_plan_id=sp.id, mode=sp.mode, error=str(e))
