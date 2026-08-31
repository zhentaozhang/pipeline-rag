"""引用核验阶段（app.chat.citation_stage）：编排判定与结果整形，不含 SSE。

三条口径必须锁住：
1. 未开启 / 无引用且无确定性落地问题时返回 None（不许白跑 LLM）；
2. 预跑任务只有"同一份正文"才能复用（base == answer），否则重算；
3. 任何异常只记日志返回 None —— 核验是兜底闸门，不能影响已流出的回答。
"""

import contextlib
from types import SimpleNamespace

import pytest

from app.chat import citation_stage


class _Tracer:
    def __init__(self):
        self.scores: list[tuple[str, float, str]] = []

    def attach_score(self, name, value, reason=""):
        self.scores.append((name, value, reason))

    @contextlib.asynccontextmanager
    async def span(self, *args, **kwargs):
        yield


class _Pending:
    def __init__(self, payload=None, *, cancelled=False, fail=None):
        self._payload = payload
        self._cancelled = cancelled
        self._fail = fail

    def cancelling(self) -> int:
        return 1 if self._cancelled else 0

    def cancelled(self) -> bool:
        return self._cancelled

    def __await__(self):
        async def _coro():
            if self._fail is not None:
                raise self._fail
            return self._payload

        return _coro().__await__()


@pytest.fixture
def stub(monkeypatch):
    """把核验链路上的所有外部依赖换成可观测的桩。"""
    monkeypatch.setattr(citation_stage, "citation_verify_enabled", lambda: True)
    monkeypatch.setattr(citation_stage, "extract_citations", lambda answer: [1, 2])
    monkeypatch.setattr(
        citation_stage,
        "audit_grounding",
        lambda answer, references: SimpleNamespace(blocking=False, issues=()),
    )
    monkeypatch.setattr(citation_stage, "render_citation_notice", lambda meta, bad: None)

    async def fake_verify(**kwargs):
        return kwargs["answer"], [], {"status": "ok"}

    monkeypatch.setattr(citation_stage, "verify_citations", fake_verify)
    monkeypatch.setitem(
        __import__("sys").modules,
        "app.common.llm_client",
        SimpleNamespace(get_chat_client=lambda: None),
    )
    monkeypatch.setitem(
        __import__("sys").modules,
        "app.infra.model_fallback",
        SimpleNamespace(ModelFallbackManager=lambda client=None: None),
    )
    return monkeypatch


async def _run(task=None, answer="答案 [1][2]", references=None, tracer=None):
    return await citation_stage.verify_answer_citations(
        answer=answer,
        references=references if references is not None else [{"content": "证据"}],
        question="问题",
        conversation_id="conv-1",
        task=task or SimpleNamespace(references=[]),
        tracer=tracer or _Tracer(),
        span_kind="retrieval",
    )


class TestSkips:
    async def test_disabled_returns_none(self, stub):
        stub.setattr(citation_stage, "citation_verify_enabled", lambda: False)
        assert await _run() is None

    async def test_no_refs_and_no_blocking_issue_returns_none(self, stub):
        stub.setattr(citation_stage, "extract_citations", lambda answer: [])
        assert await _run() is None

    async def test_blocking_grounding_runs_even_without_refs(self, stub):
        stub.setattr(citation_stage, "extract_citations", lambda answer: [])
        stub.setattr(
            citation_stage,
            "audit_grounding",
            lambda answer, references: SimpleNamespace(blocking=True, issues=("x",)),
        )

        async def fake_verify(**kwargs):
            return (
                kwargs["answer"],
                [],
                {"status": "ok", "grounding": {"issues": ["unknown_document"]}},
            )

        stub.setattr(citation_stage, "verify_citations", fake_verify)
        outcome = await _run()
        assert outcome is not None
        # 没有 [n] 却编造了文档：准确率必须归零，不能算 100%
        assert outcome.accuracy == 0.0


class TestOutcome:
    async def test_clean_verify_reports_full_accuracy(self, stub):
        tracer = _Tracer()
        outcome = await _run(tracer=tracer)
        assert outcome is not None
        assert outcome.accuracy == 1.0
        assert outcome.append_text == ""
        assert outcome.notice == ""
        assert tracer.scores[0][0] == "citation_accuracy"

    async def test_bad_refs_lower_accuracy_and_append_tail(self, stub):
        async def fake_verify(**kwargs):
            return kwargs["answer"] + "\n\n（已修正）", [1], {"status": "ok"}

        stub.setattr(citation_stage, "verify_citations", fake_verify)
        outcome = await _run()
        assert outcome is not None
        assert outcome.bad_refs == [1]
        assert outcome.accuracy == pytest.approx(0.5)
        assert outcome.append_text == "\n\n（已修正）"

    async def test_notice_sets_degradation_reason(self, stub):
        stub.setattr(citation_stage, "render_citation_notice", lambda meta, bad: "复核后仍有存疑")
        outcome = await _run()
        assert outcome is not None
        assert outcome.notice == "复核后仍有存疑"
        assert outcome.degradation_reason == "citation_unsupported"

    async def test_error_status_maps_to_unverified(self, stub):
        stub.setattr(citation_stage, "render_citation_notice", lambda meta, bad: "无法复核")

        async def fake_verify(**kwargs):
            return kwargs["answer"], [], {"status": "error"}

        stub.setattr(citation_stage, "verify_citations", fake_verify)
        outcome = await _run()
        assert outcome is not None
        assert outcome.degradation_reason == "citation_unverified"

    async def test_exception_is_swallowed(self, stub):
        async def boom(**kwargs):
            raise RuntimeError("模型挂了")

        stub.setattr(citation_stage, "verify_citations", boom)
        assert await _run() is None


class TestReuse:
    async def test_same_answer_reuses_prerun_result(self, stub):
        task = SimpleNamespace(
            references=[],
            _citation_task=_Pending(("答案 [1][2]", "答案 [1][2] 已核", [2], {"status": "ok"})),
        )

        async def must_not_run(**kwargs):
            raise AssertionError("同一份正文不该重算")

        stub.setattr(citation_stage, "verify_citations", must_not_run)
        outcome = await _run(task=task)
        assert outcome is not None
        assert outcome.bad_refs == [2]

    async def test_changed_answer_forces_recompute(self, stub):
        task = SimpleNamespace(
            references=[],
            _citation_task=_Pending(("旧的答案", "旧结果", [1], {"status": "ok"})),
        )
        outcome = await _run(task=task, answer="新的答案 [1][2]")
        assert outcome is not None
        assert outcome.bad_refs == []

    async def test_cancelled_prerun_is_ignored(self, stub):
        task = SimpleNamespace(
            references=[],
            _citation_task=_Pending(("答案 [1][2]", "x", [1], {"status": "ok"}), cancelled=True),
        )
        outcome = await _run(task=task)
        assert outcome is not None
        assert outcome.bad_refs == []

    async def test_failed_prerun_falls_back(self, stub):
        task = SimpleNamespace(
            references=[],
            _citation_task=_Pending(fail=RuntimeError("预跑失败")),
        )
        outcome = await _run(task=task)
        assert outcome is not None
        assert outcome.accuracy == 1.0
