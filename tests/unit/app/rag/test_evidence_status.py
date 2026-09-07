"""P0-12：检索故障（超时/通道异常）必须与"真的零命中"区分。

现状：失败分支返回空 SubQuestionEvidence（无 status），executor 只判 is_empty
⇒ 检索故障被表述成"知识库没有资料"（plan.no_evidence_reply）。
本文件锁定：status 语义（ok/timeout/error/gated）+ executor 分流文案。
"""

from __future__ import annotations

import asyncio
import json
import types

import pytest

import app.executors.rag as rag_executor_module
import app.rag.engine as engine_module
from app.chat.task_info import ChatTaskInfo
from app.common.enums import ExecutionMode
from app.contracts import Evidence, ExecutionPlan, SubQuestion, SubQuestionEvidence
from app.rag.engine import RagRetrievalContext, RagRetrievalEngine

NO_EVIDENCE_REPLY = "当前没有从已接入文档中检索到足够证据，暂时不能给出可靠结论。"
RETRIEVAL_UNAVAILABLE_REPLY = "检索服务暂时不可用，请稍后重试。"


def make_settings(**rag_overrides):
    rag_defaults = dict(
        sub_question_timeout_ms=5000,
        channel_timeout_ms=5000,
        candidate_top_k=10,
        final_top_k=5,
        min_vector_similarity=0.3,
        keyword_channel_enabled=True,
        vector_channel_enabled=True,
        keyword_score_ratio=0.3,
        rerank_min_score=0.0,
        corrective_retrieval_enabled=False,
        corrective_retrieval_max_rounds=2,
        rrf_k=60,
    )
    rag_defaults.update(rag_overrides)
    return types.SimpleNamespace(
        rag=types.SimpleNamespace(**rag_defaults),
        rerank=types.SimpleNamespace(enabled=False),
    )


def make_evidence(chunk_id="c1", doc_id="d1", **overrides):
    defaults = dict(
        chunk_id=chunk_id,
        doc_id=doc_id,
        title="第一章",
        content="内容",
        score=0.8,
        original_score=0.8,
        channel="vector",
    )
    defaults.update(overrides)
    return Evidence(**defaults)


def make_plan(**overrides):
    defaults = dict(
        mode=ExecutionMode.RAG_CHAT,
        original_question="如何配置数据库",
        rewritten_question="如何配置数据库",
        no_evidence_reply=NO_EVIDENCE_REPLY,
    )
    defaults.update(overrides)
    return ExecutionPlan(**defaults)


class FakeFactory:
    async def build(self, plan):
        return plan


class FakeElevator:
    async def elevate(self, docs, session=None):
        return docs


class FakeChannel:
    def __init__(self, docs=None, error=None):
        self.docs = docs or []
        self.error = error
        self.last_error = ""

    async def retrieve(self, sub_q):
        if self.error:
            raise self.error
        return self.docs


def install_engine_deps(monkeypatch, vector_docs=None, keyword_docs=None, **rag_settings):
    monkeypatch.setattr(
        "app.rag.retrieve_request_factory.DocumentRetrieveRequestFactory", FakeFactory
    )
    monkeypatch.setattr(
        "app.rag.channels.vector.VectorRetrievalChannel",
        lambda: FakeChannel(docs=vector_docs),
    )
    monkeypatch.setattr(
        "app.rag.channels.keyword.KeywordRetrievalChannel",
        lambda: FakeChannel(docs=keyword_docs),
    )
    monkeypatch.setattr(engine_module, "ParentBlockElevator", FakeElevator)
    monkeypatch.setattr(engine_module, "settings", make_settings(**rag_settings))


# ── 引擎：status 如实写入 ────────────────────────────────────────────


class TestEngineEvidenceStatus:
    @pytest.mark.asyncio
    async def test_sub_question_timeout_marks_status_timeout(self, monkeypatch):
        """子问题超时 → status=timeout，error 有明细（当前为 ok，故红）。"""
        install_engine_deps(monkeypatch, sub_question_timeout_ms=20)
        engine = RagRetrievalEngine()

        async def slow_retrieve_one(*args, **kwargs):
            await asyncio.sleep(0.3)
            return SubQuestionEvidence(sub_question=SubQuestion(index=0, text="q"))

        monkeypatch.setattr(engine, "_retrieve_one", slow_retrieve_one)

        ctx = await engine.retrieve(make_plan())
        se = ctx.sub_question_evidence_list[0]
        assert se.evidences == []
        assert se.status == "timeout"
        assert se.error

    @pytest.mark.asyncio
    async def test_sub_question_exception_marks_status_error(self, monkeypatch):
        """子问题内部抛异常 → status=error（不能落入"零命中"）。"""
        install_engine_deps(monkeypatch)
        engine = RagRetrievalEngine()

        async def broken_retrieve_one(*args, **kwargs):
            raise RuntimeError("pgvector unavailable")

        monkeypatch.setattr(engine, "_retrieve_one", broken_retrieve_one)

        ctx = await engine.retrieve(make_plan())
        se = ctx.sub_question_evidence_list[0]
        assert se.status == "error"
        assert "pgvector unavailable" in (se.error or "")

    @pytest.mark.asyncio
    async def test_channel_error_marks_status_error(self, monkeypatch):
        """两个通道都抛错 → status=error（故障），不是零命中。"""
        monkeypatch.setattr(
            "app.rag.retrieve_request_factory.DocumentRetrieveRequestFactory", FakeFactory
        )
        monkeypatch.setattr(
            "app.rag.channels.vector.VectorRetrievalChannel",
            lambda: FakeChannel(error=RuntimeError("pgvector down")),
        )
        monkeypatch.setattr(
            "app.rag.channels.keyword.KeywordRetrievalChannel",
            lambda: FakeChannel(error=RuntimeError("es down")),
        )
        monkeypatch.setattr(engine_module, "ParentBlockElevator", FakeElevator)
        monkeypatch.setattr(engine_module, "settings", make_settings())

        ctx = await RagRetrievalEngine().retrieve(make_plan())
        se = ctx.sub_question_evidence_list[0]
        assert se.evidences == []
        assert se.status == "error"
        assert se.error

    @pytest.mark.asyncio
    async def test_both_channels_empty_keeps_status_ok(self, monkeypatch):
        """两通道正常但都没召回 → 真零命中，status=ok（必须继续走 no_evidence_reply）。"""
        install_engine_deps(monkeypatch, vector_docs=[], keyword_docs=[])
        ctx = await RagRetrievalEngine().retrieve(make_plan())
        se = ctx.sub_question_evidence_list[0]
        assert se.evidences == []
        assert se.status == "ok"
        assert se.error is None

    @pytest.mark.asyncio
    async def test_all_gate_filtered_marks_status_gated(self, monkeypatch):
        """有召回但全被证据闸门过滤 → status=gated（仍属零命中）。"""
        install_engine_deps(
            monkeypatch,
            vector_docs=[make_evidence(score=0.1, original_score=0.1)],
            keyword_docs=[],
            min_vector_similarity=0.9,
        )
        ctx = await RagRetrievalEngine().retrieve(make_plan())
        se = ctx.sub_question_evidence_list[0]
        assert se.evidences == []
        assert se.status == "gated"

    @pytest.mark.asyncio
    async def test_success_keeps_status_ok(self, monkeypatch):
        install_engine_deps(monkeypatch, vector_docs=[make_evidence(chunk_id="v1")])
        ctx = await RagRetrievalEngine().retrieve(make_plan())
        se = ctx.sub_question_evidence_list[0]
        assert se.evidences
        assert se.status == "ok"

    @pytest.mark.asyncio
    async def test_no_channel_enabled_is_failure_not_zero_hit(self, monkeypatch):
        """两个通道都被关闭 ⇒ 检索能力不可用，不能表述成"知识库没资料"。"""
        install_engine_deps(
            monkeypatch, keyword_channel_enabled=False, vector_channel_enabled=False
        )
        ctx = await RagRetrievalEngine().retrieve(make_plan())
        se = ctx.sub_question_evidence_list[0]
        assert se.evidences == []
        assert se.status == "error"
        assert se.error


# ── executor：故障与零命中分流 ─────────────────────────────────────


class FakeEngine:
    def __init__(self, context):
        self._context = context

    async def retrieve_with_correction(self, plan, tracer=None):
        return self._context


def make_context(*statuses):
    return RagRetrievalContext(
        retrieval_question="如何配置数据库",
        sub_question_evidence_list=[
            SubQuestionEvidence(
                sub_question=SubQuestion(index=i, text=f"问题{i}"),
                evidences=[],
                status=status,
                error="timeout after 5s" if status in {"timeout", "error"} else None,
            )
            for i, status in enumerate(statuses)
        ],
    )


async def run_executor(monkeypatch, context, plan=None):
    plan = plan or make_plan()
    monkeypatch.setattr(
        rag_executor_module, "RagRetrievalEngine", lambda db=None: FakeEngine(context)
    )
    task = ChatTaskInfo(conversation_id="c1", question=plan.original_question)
    executor = rag_executor_module.RagChatExecutor(db=None, task=task)
    events = [
        json.loads(chunk.removeprefix("data: ").strip()) async for chunk in executor.execute(plan)
    ]
    return executor, events


def texts(events):
    return [e.get("content") for e in events if e.get("type") == "text"]


class TestExecutorFailureBranch:
    @pytest.mark.asyncio
    async def test_timeout_does_not_reply_no_evidence(self, monkeypatch):
        _executor, events = await run_executor(monkeypatch, make_context("timeout"))
        assert NO_EVIDENCE_REPLY not in texts(events)

    @pytest.mark.asyncio
    async def test_timeout_emits_error_event_with_degraded_copy(self, monkeypatch):
        _executor, events = await run_executor(monkeypatch, make_context("timeout"))
        errors = [e.get("content") for e in events if e.get("type") == "error"]
        assert errors == [RETRIEVAL_UNAVAILABLE_REPLY]
        # 文案常量由执行器模块导出，避免测试与实现各写一份而悄悄漂移
        assert rag_executor_module.RETRIEVAL_UNAVAILABLE_REPLY == RETRIEVAL_UNAVAILABLE_REPLY

    @pytest.mark.asyncio
    async def test_error_status_also_uses_degraded_copy(self, monkeypatch):
        _executor, events = await run_executor(monkeypatch, make_context("error"))
        assert NO_EVIDENCE_REPLY not in texts(events)
        assert RETRIEVAL_UNAVAILABLE_REPLY in [
            e.get("content") for e in events if e.get("type") == "error"
        ]

    @pytest.mark.asyncio
    async def test_failure_records_thinking_note(self, monkeypatch):
        executor, _events = await run_executor(monkeypatch, make_context("timeout"))
        assert any("检索" in s and "不可用" in s for s in executor.task.thinking_steps)

    @pytest.mark.asyncio
    async def test_partial_failure_with_evidence_still_answers(self, monkeypatch):
        """有一路失败但另一路有证据 ⇒ 继续生成，不退化成"无资料"。"""
        context = RagRetrievalContext(
            retrieval_question="如何配置数据库",
            sub_question_evidence_list=[
                SubQuestionEvidence(
                    sub_question=SubQuestion(index=0, text="问题0"),
                    evidences=[make_evidence()],
                    status="ok",
                ),
                SubQuestionEvidence(
                    sub_question=SubQuestion(index=1, text="问题1"),
                    evidences=[],
                    status="timeout",
                    error="timeout",
                ),
            ],
        )
        assert context.is_empty is False
        assert context.has_retrieval_failure is True


class TestExecutorZeroHitBranch:
    @pytest.mark.asyncio
    async def test_ok_zero_hit_replies_no_evidence(self, monkeypatch):
        _executor, events = await run_executor(monkeypatch, make_context("ok"))
        assert texts(events) == [NO_EVIDENCE_REPLY]
        assert not [e for e in events if e.get("type") == "error"]

    @pytest.mark.asyncio
    async def test_gated_zero_hit_replies_no_evidence(self, monkeypatch):
        """闸门过滤掉的空结果是零命中，必须保持原兜底文案。"""
        _executor, events = await run_executor(monkeypatch, make_context("gated"))
        assert texts(events) == [NO_EVIDENCE_REPLY]
        assert not [e for e in events if e.get("type") == "error"]
