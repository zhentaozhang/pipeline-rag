"""决策链留痕（app/rag/retrieve_stage.py::build_decision_chain）。

目的只有一个：能回答"这条 gold 死在哪一步"。因此断言的是淘汰阶段，
不是文案或计数装饰。
"""

from app.contracts import Evidence
from app.rag import retrieve_stage
from app.rag.engine_types import RetrievalChannelResult


def ev(chunk_id, score=0.5, content=None):
    return Evidence(
        chunk_id=chunk_id,
        doc_id="doc-1",
        title="文档",
        content=content if content is not None else f"内容{chunk_id}",
        score=score,
        original_score=score,
    )


def _chain(**overrides):
    kwargs = dict(
        final_docs=[ev("a")],
        raw_results=[
            RetrievalChannelResult(channel_name="vector", documents=[ev("a", 0.8), ev("b", 0.7)]),
            RetrievalChannelResult(channel_name="keyword", documents=[ev("c", 12.0)]),
        ],
        vector_accepted=[ev("a", 0.8)],
        keyword_accepted=[ev("c", 12.0)],
        merged=[ev("a"), ev("c")],
        reranked=[ev("a"), ev("c")],
        reranked_filtered=[ev("a")],
        parent_candidates=[ev("a")],
    )
    kwargs.update(overrides)
    return {item["chunk_id"]: item for item in retrieve_stage.build_decision_chain(**kwargs)}


class TestDropStage:
    def test_final_candidate_has_no_drop_stage(self):
        chain = _chain()
        assert "drop_stage" not in chain["a"]
        assert chain["a"]["ranks"]["final"] == 1

    def test_gate_filtered_candidate_drops_at_accepted(self):
        assert _chain()["b"]["drop_stage"] == "accepted"

    def test_rerank_filter_drop_is_attributed(self):
        assert _chain()["c"]["drop_stage"] == "reranked_filtered"

    def test_parent_drop_is_attributed(self):
        chain = _chain(final_docs=[], parent_candidates=[])
        # a 通过重排过滤后没进父块提升
        assert chain["a"]["drop_stage"] == "parent"

    def test_final_drop_is_attributed(self):
        chain = _chain(final_docs=[])
        # a 进了父块提升，但最终 top-k 截断把它挤出
        assert chain["a"]["drop_stage"] == "final"


class TestScores:
    def test_vector_and_keyword_scores_stay_separate(self):
        chain = _chain()
        assert chain["a"]["vector_score"] == 0.8
        assert "keyword_score" not in chain["a"]
        assert chain["c"]["keyword_score"] == 12.0
        assert "vector_score" not in chain["c"]

    def test_rerank_score_is_recorded_when_present(self):
        scored = ev("a")
        scored.rerank_score = 0.91
        chain = _chain(
            final_docs=[scored],
            reranked_filtered=[scored],
            parent_candidates=[scored],
        )
        assert chain["a"]["rerank_score"] == 0.91


class TestSummarizeStages:
    def _call(self, **overrides):
        kwargs = dict(
            final_docs=[ev("a")],
            raw_results=[],
            vector_accepted=[ev("a")],
            keyword_accepted=[],
            merged=[ev("a")],
            reranked=[ev("a")],
            reranked_filtered=[ev("a")],
            parent_candidates=[ev("a")],
        )
        kwargs.update(overrides)
        return retrieve_stage.summarize_stages(**kwargs)

    def test_decision_chain_is_always_present(self):
        trace = self._call()
        assert trace["decision_chain"][0]["chunk_id"] == "a"

    def test_profile_is_recorded_when_present(self):
        from app.rag.query_profile import build_query_profile

        trace = self._call(profile=build_query_profile("第8条"))
        assert trace["query_profile"]["kind"] == "exact_id"
        assert trace["query_profile"]["clauses"] == ["8"]

    def test_profile_absent_for_unprofiled_callers(self):
        trace = self._call()
        assert "query_profile" not in trace
