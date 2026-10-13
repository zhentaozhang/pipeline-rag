"""Pipeline 模式基础设施：Pipeline[C, R] 泛型管道。

顺序执行 Stage，支持 TERMINATE 短路、SKIP 跳过与 .when() 条件执行。

曾放在 app/common/：那时它是「跨包复用的基础设施」，但实际 10 个 import 全部来自
orchestrator（9 个 stage + 主编排器），common 只挂了个名字。按就近放置原则搬到唯一
消费方旁边；附带收益是 common → observability 的唯一一条边随之消失。
"""

import asyncio
import time
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum, auto
from typing import Any, Generic, TypeVar

import structlog

logger = structlog.get_logger(__name__)

C = TypeVar("C")
R = TypeVar("R")

# 单阶段耗时超过该阈值时额外记一条结构化日志（用于定位延迟黑洞）。
# 注意：指标埋点不受该阈值限制，见 Pipeline.run。
_SLOW_STAGE_THRESHOLD_MS = 50


class StageSignal(StrEnum):
    """Stage 返回信号：控制管道执行流程"""

    CONTINUE = auto()  # 继续到下一 Stage
    TERMINATE = auto()  # 终止管道，立即返回 plan
    SKIP = auto()  # 跳过当前 Stage 的剩余处理


@dataclass
class StageResult(Generic[C, R]):
    """Stage 的执行结果"""

    signal: StageSignal = StageSignal.CONTINUE
    context: C | None = None  # CONTINUE 时携带更新后的上下文
    plan: R | None = None  # TERMINATE 时携带最终结果


class Stage(ABC, Generic[C, R]):
    """管道中单个处理阶段的抽象基类。

    ``name`` 供日志与指标使用：子类未显式声明时自动取类名，
    因此 Pipeline 不再需要用 getattr 链去猜测阶段名。
    """

    name: str = ""

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        # 显式声明优先；未声明则用类名兜底（测试桩常在 __init__ 里覆盖实例属性）
        if not cls.__dict__.get("name"):
            cls.name = cls.__name__

    @abstractmethod
    async def process(self, ctx: C) -> StageResult[C, R]: ...


@dataclass
class PipelineStage(Generic[C, R]):
    """管道阶段的包装器，支持条件执行。

    ``writes`` 声明该阶段会写哪些上下文字段：串行执行时不需要它，但放进
    ``ParallelGroup`` 后，两个阶段并发写同一字段会产生竞态，必须在构建期就拒绝。
    """

    handler: Stage[C, R]
    condition: Callable[[C], bool] | None = None
    writes: frozenset[str] = frozenset()

    @property
    def name(self) -> str:
        """阶段名（来自 handler），供日志与指标统一取用。"""
        return self.handler.name

    def when(self, cond: Callable[[C], bool]) -> "PipelineStage[C, R]":
        self.condition = cond
        return self


@dataclass
class ParallelGroup(Generic[C, R]):
    """一组可并发的阶段。

    约束（构建期校验，不等到线上竞态）：
    - 组内每个阶段必须声明 ``writes``；
    - 组内 ``writes`` 必须两两不相交；
    - 组内阶段必须就地写上下文，不能返回新的 context 对象（并发结果无法合并）。

    ``TERMINATE`` 在组内不会取消兄弟阶段——gather 结束后按声明顺序取第一个终止结果。
    需要"一个失败立刻停"的组合不适合放进并行组。
    """

    stages: list[PipelineStage[C, R]]
    name: str = "parallel"

    def __post_init__(self) -> None:
        if not self.stages:
            raise ValueError(f"ParallelGroup '{self.name}' 至少需要一个 stage")
        owners: dict[str, str] = {}
        for stage in self.stages:
            if not stage.writes:
                raise ValueError(f"并行组 '{self.name}' 的 stage '{stage.name}' 必须声明 writes")
            for field in stage.writes:
                if field in owners:
                    raise ValueError(
                        f"并行组 '{self.name}' 写集合冲突：'{field}' 同时被 "
                        f"'{owners[field]}' 与 '{stage.name}' 写入"
                    )
                owners[field] = stage.name

    def active(self, ctx: C) -> list[PipelineStage[C, R]]:
        return [s for s in self.stages if s.condition is None or s.condition(ctx)]


class PipelineError(Exception):
    """管道执行异常"""


class Pipeline(Generic[C, R]):
    """按顺序执行 PipelineStage，把每个 StageResult 的指令翻译成继续 / 终止 / 跳过。"""

    def __init__(
        self, stages: list[PipelineStage[C, R] | ParallelGroup[C, R]] | None = None
    ) -> None:
        self.stages = stages or []

    async def run(self, ctx: C) -> R:
        for node in self.stages:
            if isinstance(node, ParallelGroup):
                plan = await self._run_parallel(node, ctx)
                if plan is not None:
                    return plan
                continue

            # 条件检查：不满足则跳过
            if node.condition is not None and not node.condition(ctx):
                continue

            result = await self._run_one(node, ctx)

            if result.signal == StageSignal.TERMINATE:
                if result.plan is not None:
                    return result.plan
                raise PipelineError(f"Stage '{node.name}' 返回 TERMINATE 信号但未提供 plan")

            if result.signal == StageSignal.CONTINUE and result.context is not None:
                ctx = result.context

            # SKIP: 不做任何操作，继续下一 stage

        raise PipelineError("管道执行完毕但未产生结果：所有 Stage 均返回 CONTINUE")

    async def _run_one(self, stage: PipelineStage[C, R], ctx: C) -> StageResult[C, R]:
        _t0 = time.monotonic()
        try:
            result = await stage.handler.process(ctx)
        except Exception:
            _elapsed_ms = (time.monotonic() - _t0) * 1000
            self._record_stage_duration(stage.name, _elapsed_ms, status="error")
            self._log_slow_stage(stage.name, _elapsed_ms, status="error")
            raise

        _elapsed_ms = (time.monotonic() - _t0) * 1000
        self._record_stage_duration(stage.name, _elapsed_ms, status="ok")
        self._log_slow_stage(stage.name, _elapsed_ms, status="ok")
        return result

    async def _run_parallel(self, group: ParallelGroup[C, R], ctx: C) -> R | None:
        active = group.active(ctx)
        if not active:
            return None

        results = await asyncio.gather(
            *(self._run_one(stage, ctx) for stage in active),
            return_exceptions=True,
        )

        # 异常优先：保持与串行执行一致的错误语义（按声明顺序取第一个失败）
        for _stage, result in zip(active, results, strict=False):
            if isinstance(result, BaseException):
                raise result

        for stage, result in zip(active, results, strict=False):
            assert not isinstance(result, BaseException)
            if result.signal == StageSignal.TERMINATE:
                if result.plan is None:
                    raise PipelineError(f"Stage '{stage.name}' 返回 TERMINATE 信号但未提供 plan")
                return result.plan

        for stage, result in zip(active, results, strict=False):
            assert not isinstance(result, BaseException)
            if (
                result.signal == StageSignal.CONTINUE
                and result.context is not None
                and result.context is not ctx
            ):
                raise PipelineError(
                    f"并行组 '{group.name}' 的 stage '{stage.name}' 返回了新的 context；"
                    "并发阶段必须就地修改上下文"
                )
        return None

    @staticmethod
    def _record_stage_duration(stage_name: str, elapsed_ms: float, status: str) -> None:
        """记录所有执行阶段（包含快速成功与失败阶段）的完整时延样本。"""
        try:
            from app.observability.metric_defs import STAGE_DURATION_SECONDS

            STAGE_DURATION_SECONDS.labels(kind="stage", name=stage_name, status=status).observe(
                elapsed_ms / 1000.0
            )
        except Exception:  # 耗时埋点失败不影响主流程
            # 指标系统故障不得阻断业务管道。
            pass

    @staticmethod
    def _log_slow_stage(stage_name: str, elapsed_ms: float, status: str) -> None:
        if elapsed_ms >= _SLOW_STAGE_THRESHOLD_MS:
            logger.info(
                "stage timing",
                stage=stage_name,
                elapsed_ms=round(elapsed_ms, 1),
                status=status,
            )

    def add_stage(self, stage: PipelineStage[C, R] | ParallelGroup[C, R]) -> "Pipeline[C, R]":
        self.stages.append(stage)
        return self
