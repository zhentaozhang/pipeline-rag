"""Pipeline 并行组：并发执行、写集合校验与错误语义。"""

import asyncio
from dataclasses import dataclass, field

import pytest

from app.orchestrator.pipeline import (
    ParallelGroup,
    Pipeline,
    PipelineError,
    PipelineStage,
    Stage,
    StageResult,
    StageSignal,
)


@dataclass
class _Ctx:
    values: dict = field(default_factory=dict)


class _Stage(Stage):
    def __init__(self, name, fn):
        self.name = name
        self._fn = fn

    async def process(self, ctx):
        return await self._fn(ctx)


def _stage(name, fn, writes=()):
    return PipelineStage(_Stage(name, fn), writes=frozenset(writes))


async def _continue(ctx):
    return StageResult(signal=StageSignal.CONTINUE, context=ctx)


async def _noop(ctx):
    return StageResult(signal=StageSignal.CONTINUE, context=ctx)


def _finish_stage():
    async def _finish(ctx):
        return StageResult(signal=StageSignal.TERMINATE, plan="done")

    return PipelineStage(_Stage("finish", _finish))


class TestConcurrency:
    @pytest.mark.asyncio
    async def test_group_runs_stages_concurrently(self):
        """A 等待 B 置位：串行执行会超时，并发才能通过。"""
        started = asyncio.Event()
        release = asyncio.Event()

        async def first(ctx):
            started.set()
            await asyncio.wait_for(release.wait(), 1.0)
            ctx.values["first"] = True
            return StageResult(signal=StageSignal.CONTINUE, context=ctx)

        async def second(ctx):
            await asyncio.wait_for(started.wait(), 1.0)
            release.set()
            ctx.values["second"] = True
            return StageResult(signal=StageSignal.CONTINUE, context=ctx)

        pipeline = Pipeline(
            [
                ParallelGroup(
                    name="pair",
                    stages=[
                        _stage("first", first, {"first"}),
                        _stage("second", second, {"second"}),
                    ],
                ),
                _finish_stage(),
            ]
        )
        ctx = _Ctx()
        assert await asyncio.wait_for(pipeline.run(ctx), 2.0) == "done"
        assert ctx.values == {"first": True, "second": True}

    @pytest.mark.asyncio
    async def test_condition_filters_stage_in_group(self):
        ran = []

        async def mark(ctx):
            ran.append("ok")
            return StageResult(signal=StageSignal.CONTINUE, context=ctx)

        group = ParallelGroup(
            name="g",
            stages=[
                _stage("skipped", _continue, {"a"}),
                PipelineStage(
                    _Stage("marked", mark),
                    condition=lambda ctx: False,
                    writes=frozenset({"b"}),
                ),
            ],
        )
        pipeline = Pipeline([group, _finish_stage()])
        await pipeline.run(_Ctx())
        assert ran == []


class TestWriteSetValidation:
    def test_overlapping_writes_rejected(self):
        with pytest.raises(ValueError, match="写集合冲突"):
            ParallelGroup(
                name="bad",
                stages=[
                    _stage("a", _noop, {"same"}),
                    _stage("b", _noop, {"same"}),
                ],
            )

    def test_group_stage_must_declare_writes(self):
        with pytest.raises(ValueError, match="必须声明 writes"):
            ParallelGroup(name="bad", stages=[_stage("a", _noop)])

    def test_empty_group_rejected(self):
        with pytest.raises(ValueError, match="至少需要一个 stage"):
            ParallelGroup(name="empty", stages=[])


class TestSignalHandling:
    @pytest.mark.asyncio
    async def test_terminate_in_group_returns_plan(self):
        async def stop(ctx):
            return StageResult(signal=StageSignal.TERMINATE, plan="stop")

        group = ParallelGroup(
            name="g",
            stages=[_stage("ok", _continue, {"a"}), _stage("stop", stop, {"b"})],
        )
        assert await Pipeline([group]).run(_Ctx()) == "stop"

    @pytest.mark.asyncio
    async def test_terminate_without_plan_raises(self):
        async def stop(ctx):
            return StageResult(signal=StageSignal.TERMINATE, plan=None)

        group = ParallelGroup(name="g", stages=[_stage("stop", stop, {"a"})])
        with pytest.raises(PipelineError):
            await Pipeline([group]).run(_Ctx())

    @pytest.mark.asyncio
    async def test_exception_in_group_propagates(self):
        async def boom(ctx):
            raise RuntimeError("boom")

        group = ParallelGroup(
            name="g",
            stages=[_stage("ok", _continue, {"a"}), _stage("boom", boom, {"b"})],
        )
        with pytest.raises(RuntimeError, match="boom"):
            await Pipeline([group]).run(_Ctx())

    @pytest.mark.asyncio
    async def test_parallel_stage_must_mutate_in_place(self):
        async def replace(ctx):
            return StageResult(signal=StageSignal.CONTINUE, context=_Ctx())

        group = ParallelGroup(name="g", stages=[_stage("replace", replace, {"a"})])
        with pytest.raises(PipelineError, match="必须就地修改上下文"):
            await Pipeline([group]).run(_Ctx())
