"""检索管道纯计算段（app/rag/retrieve_stage）：融合权重、自适应截断、留痕汇总。

这些函数原本埋在 engine._retrieve_one 的 220 行里，只靠整条流水线的集成测试覆盖。
拆出来之后它们的口径（权重怎么乘、trace 有哪些键）应当能被单独锁住。
"""

from types import SimpleNamespace

from app.contracts import Evidence
from app.rag import retrieve_stage
from app.rag.engine_types import RetrievalChannelResult


def _ev(chunk_id: str, score: float = 0.5, content: str | None = None) -> Evidence:
    # original_score 是 adaptive-k 的判据（split 前通道原始得分），score 是融合后得分；
    # 两者都要给，否则自适应截断会把全 0 视为"无区分度"直接走 min_k。
    return Evidence(
        chunk_id=chunk_id,
        doc_id="doc-1",
        title="文档",
        content=content if content is not None else f"内容{chunk_id}",
        score=score,
        original_score=score,
    )


def _settings(**rag_overrides):
    rag = SimpleNamespace(
        rrf_vector_weight=1.0,
        rrf_keyword_weight=1.0,
        rrf_k=60,
        candidate_top_k=10,
    )
    for key, value in rag_overrides.items():
        setattr(rag, key, value)
    return SimpleNamespace(rag=rag)


class TestFuseChannels:
    def test_plain_rrf_keeps_both_channels(self):
        merged = retrieve_stage.fuse_channels([_ev("a")], [_ev("b")], "问题", settings=_settings())
        assert {e.chunk_id for e in merged} == {"a", "b"}

    def test_candidate_top_k_truncates(self):
        vector = [_ev(f"v{i}", 1.0 - i / 100) for i in range(5)]
        merged = retrieve_stage.fuse_channels(
            vector, [], "问题", settings=_settings(candidate_top_k=2)
        )
        assert len(merged) == 2

    def test_identifier_profile_promotes_keyword(self):
        from app.rag.query_profile import build_query_profile

        merged = retrieve_stage.fuse_channels(
            [_ev("vector-hit")],
            [_ev("keyword-hit")],
            "第 12 条",
            settings=_settings(candidate_top_k=1),
            profile=build_query_profile("第 12 条"),
        )
        assert merged[0].chunk_id == "keyword-hit"

    def test_concept_profile_promotes_vector(self):
        from app.rag.query_profile import build_query_profile

        merged = retrieve_stage.fuse_channels(
            [_ev("vector-hit")],
            [_ev("keyword-hit")],
            "如何理解这个理念",
            settings=_settings(candidate_top_k=1),
            profile=build_query_profile("如何理解这个理念"),
        )
        assert merged[0].chunk_id == "vector-hit"


class TestSummarizeStages:
    def test_channel_trace_counts_each_stage(self):
        raw = [
            RetrievalChannelResult(channel_name="vector", documents=[_ev("v1"), _ev("v2")]),
            RetrievalChannelResult(channel_name="keyword", documents=[_ev("k1")]),
        ]
        trace = retrieve_stage.summarize_stages(
            final_docs=[_ev("v1")],
            raw_results=raw,
            vector_accepted=[_ev("v1", content="")],
            keyword_accepted=[_ev("k1")],
            merged=[_ev("v1"), _ev("k1")],
            reranked=[_ev("k1")],
            reranked_filtered=[_ev("k1")],
            parent_candidates=[_ev("v1"), _ev("k1")],
        )
        assert trace["vector_recalled"] == 2
        assert trace["keyword_recalled"] == 1
        assert trace["vector_accepted"] == 1
        assert trace["fused"] == 2
        assert trace["parent"] == 2
        assert set(trace["stage_candidates"]) == {
            "vector",
            "keyword",
            "fused",
            "reranked",
            "parent",
            "final",
        }

    def test_empty_content_is_filtered_from_candidates(self):
        trace = retrieve_stage.summarize_stages(
            final_docs=[_ev("f", content="")],
            raw_results=[],
            vector_accepted=[_ev("v", content="")],
            keyword_accepted=[],
            merged=[],
            reranked=[],
            reranked_filtered=[],
            parent_candidates=[],
        )
        assert trace["stage_candidates"]["vector"] == []
        assert trace["stage_candidates"]["final"] == []
        assert trace["vector_recalled"] == 0

    def test_missing_channel_reports_zero(self):
        trace = retrieve_stage.summarize_stages(
            final_docs=[],
            raw_results=[RetrievalChannelResult(channel_name="vector")],
            vector_accepted=[],
            keyword_accepted=[],
            merged=[],
            reranked=[],
            reranked_filtered=[],
            parent_candidates=[],
        )
        assert trace["keyword_recalled"] == 0


class TestChannelSpans:
    def test_span_name_and_status_follow_channel_result(self):
        spans = retrieve_stage.channel_spans(
            [
                RetrievalChannelResult(channel_name="vector", duration_ms=30, recalled_count=4),
                RetrievalChannelResult(
                    channel_name="keyword", duration_ms=5, error_message="timeout"
                ),
            ],
            trace_id="trace-1",
            parent_span_id="span-0",
        )
        assert [s.name for s in spans] == ["vector_channel", "keyword_channel"]
        assert spans[0].status.value == "ok"
        assert spans[1].status.value == "error"
        assert spans[0].metadata["recalled"] == 4
        assert spans[0].parent_span_id == "span-0"
        assert spans[1].duration_ms == 5
