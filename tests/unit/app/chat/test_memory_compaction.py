"""会话摘要构建的纯函数测试：规则摘要、预算裁剪、提示词渲染（无 DB、无模型）。"""

from types import SimpleNamespace

from app.chat.compaction import (
    CompactionPolicy,
    _fallback_summary,
    _normalize_payload,
    _synthesize_summary,
    compress,
)
from app.chat.history import ConversationSummaryPayload, render_summary_text


def _exchange(question: str, answer: str = "", eid: int = 0) -> SimpleNamespace:
    return SimpleNamespace(question=question, answer=answer, id=eid)


class TestFallbackSummary:
    def test_empty_batch_keeps_payload(self):
        merged = _fallback_summary(ConversationSummaryPayload(summary="已有摘要"), [])
        assert merged.summary == "已有摘要"
        assert merged.pending_questions == []

    def test_appends_highlights_to_summary(self):
        merged = _fallback_summary(
            ConversationSummaryPayload(summary=""), [_exchange("问题A", "结论A")]
        )
        assert "用户关注：问题A" in merged.summary
        assert "已有结论：结论A" in merged.summary

    def test_limits_highlights_to_four(self):
        batch = [_exchange(f"q{i}", f"a{i}") for i in range(6)]
        merged = _fallback_summary(ConversationSummaryPayload(), batch)
        assert merged.summary.count("用户关注：") <= 4

    def test_sets_conversation_goal_from_last_question_when_empty(self):
        merged = _fallback_summary(
            ConversationSummaryPayload(), [_exchange("q1"), _exchange("目标问题")]
        )
        assert merged.conversation_goal == "目标问题"

    def test_keeps_existing_conversation_goal(self):
        payload = ConversationSummaryPayload(conversation_goal="原有目标")
        assert _fallback_summary(payload, [_exchange("新问题")]).conversation_goal == "原有目标"

    def test_appends_pending_questions_deduplicated(self):
        payload = ConversationSummaryPayload(pending_questions=["已有"])
        merged = _fallback_summary(payload, [_exchange("q1"), _exchange("已有")])
        assert merged.pending_questions == ["已有", "q1"]

    def test_extracts_retrieval_hints_from_last_question(self):
        merged = _fallback_summary(
            ConversationSummaryPayload(), [_exchange("RAG chunk_size 如何设置")]
        )
        assert merged.retrieval_hints

    def test_clips_summary_to_configured_budget(self, monkeypatch):
        monkeypatch.setattr("app.chat.compaction.settings.memory.max_summary_chars", 50)
        merged = _fallback_summary(
            ConversationSummaryPayload(), [_exchange("长" * 100, "长" * 100)]
        )
        assert len(merged.summary) <= 50

    def test_does_not_mutate_input_payload(self):
        payload = ConversationSummaryPayload(summary="原摘要")
        _fallback_summary(payload, [_exchange("q", "a")])
        assert payload.summary == "原摘要"


class TestNormalizePayload:
    def test_clips_summary_to_max(self):
        normalized = _normalize_payload(ConversationSummaryPayload(summary="x" * 100), 20)
        assert len(normalized.summary) <= 20

    def test_synthesizes_summary_when_empty(self):
        normalized = _normalize_payload(
            ConversationSummaryPayload(
                conversation_goal="目标", stable_facts=["事实1"], pending_questions=["待办"]
            ),
            1400,
        )
        assert "目标：目标" in normalized.summary
        assert "事实：事实1" in normalized.summary

    def test_empty_payload_keeps_empty_summary(self):
        assert _normalize_payload(ConversationSummaryPayload(), 1400).summary == ""

    def test_dedupes_and_limits_sections(self):
        normalized = _normalize_payload(
            ConversationSummaryPayload(stable_facts=["a", "a", "b", ""]), 1400
        )
        assert normalized.stable_facts == ["a", "b"]


class TestSynthesizeSummary:
    def test_empty_payload_returns_empty(self):
        assert _synthesize_summary(ConversationSummaryPayload(), 1400) == ""

    def test_joins_goal_facts_pending(self):
        text = _synthesize_summary(
            ConversationSummaryPayload(
                conversation_goal="目标", stable_facts=["事实"], pending_questions=["待办"]
            ),
            1400,
        )
        assert "目标：目标" in text and "事实：事实" in text and "待跟进：待办" in text


class TestCompressIsPure:
    def test_same_input_same_output(self):
        batch = [_exchange("q1", "a1")]
        policy = CompactionPolicy(max_summary_chars=200)
        first = compress(ConversationSummaryPayload(), batch, policy)
        second = compress(ConversationSummaryPayload(), batch, policy)
        assert first.model_dump() == second.model_dump()

    def test_policy_budget_wins_over_global_settings(self, monkeypatch):
        monkeypatch.setattr("app.chat.compaction.settings.memory.max_summary_chars", 1000)
        out = compress(
            ConversationSummaryPayload(),
            [_exchange("长" * 200)],
            CompactionPolicy(max_summary_chars=30),
        )
        assert len(out.summary) <= 30

    def test_never_reads_previous_snapshot_from_db(self):
        """compress 只有 (existing, batch, policy) 三个入参，没有 db/session。"""
        import inspect

        params = list(inspect.signature(compress).parameters)
        assert params == ["existing", "batch", "policy"]


class TestRenderSummaryText:
    def test_renders_all_section_titles(self):
        text = render_summary_text(
            ConversationSummaryPayload(
                summary="摘要",
                conversation_goal="目标",
                stable_facts=["f1"],
                user_preferences=["p1"],
                resolved_points=["r1"],
                pending_questions=["q1"],
                retrieval_hints=["h1"],
            )
        )
        for title in (
            "长期会话摘要",
            "会话目标",
            "已确认事实",
            "用户偏好与约束",
            "已解决问题",
            "待跟进问题",
            "检索提示",
        ):
            assert f"【{title}】" in text
        assert "- f1" in text

    def test_empty_payload_returns_empty(self):
        assert render_summary_text(ConversationSummaryPayload()) == ""

    def test_skips_empty_sections(self):
        text = render_summary_text(ConversationSummaryPayload(summary="只有摘要"))
        assert "【长期会话摘要】" in text
        assert "【会话目标】" not in text

    def test_respects_char_budget(self):
        payload = ConversationSummaryPayload(summary="长" * 500)
        assert len(render_summary_text(payload, max_chars=40)) <= 40
