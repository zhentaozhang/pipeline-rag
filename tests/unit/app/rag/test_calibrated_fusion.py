"""校准加权融合（app/rag/fusion.py::calibrated_fusion）与融合算法分叉。

与 RRF 的核心差异：保留通道内分数的强度信息，而不是只看位次。
"""

from types import SimpleNamespace

import pytest

from app.contracts import Evidence
from app.rag import retrieve_stage
from app.rag.fusion import calibrated_fusion
from app.rag.query_profile import build_query_profile


def ev(chunk_id, score=1.0, channel="vector"):
    return Evidence(
        chunk_id=chunk_id,
        doc_id="doc-1",
        title="t",
        content=f"内容{chunk_id}",
        score=score,
        original_score=score,
        channel=channel,
    )


class TestCalibratedFusion:
    def test_empty_inputs(self):
        assert calibrated_fusion([], []) == []

    def test_single_channel_orders_by_normalized_score(self):
        result = calibrated_fusion([ev("a", 0.9), ev("b", 0.6), ev("c", 0.6)], [])
        assert [e.chunk_id for e in result] == ["a", "b", "c"]
        assert result[0].score == 1.0
        assert result[1].score == 0.0

    def test_same_chunk_in_both_channels_is_hybrid_and_summed(self):
        result = calibrated_fusion([ev("a", 0.8)], [ev("a", 5.0, channel="keyword")])
        assert len(result) == 1
        assert result[0].channel == "hybrid"
        assert result[0].score == 2.0

    def test_weight_shifts_channel_influence(self):
        vector = [ev("v", 1.0)]
        keyword = [ev("k", 1.0, channel="keyword")]
        result = calibrated_fusion(vector, keyword, vector_weight=2.0, keyword_weight=1.0)
        scores = {e.chunk_id: e.score for e in result}
        assert scores["v"] == 2.0
        assert scores["k"] == 1.0
        assert result[0].chunk_id == "v"

    def test_tied_scores_get_neutral_value(self):
        """全并列时 min-max 无区分度，给中位 0.5 而不是满分。"""
        result = calibrated_fusion([ev("a", 0.7), ev("b", 0.7)], [])
        assert all(e.score == 0.5 for e in result)

    def test_single_candidate_gets_full_score(self):
        result = calibrated_fusion([ev("a", 0.3)], [])
        assert result[0].score == 1.0

    def test_evidence_not_mutated(self):
        source = ev("a", 0.8)
        calibrated_fusion([source], [])
        assert source.score == 0.8


def _settings(**overrides):
    rag = SimpleNamespace(
        rrf_vector_weight=1.0,
        rrf_keyword_weight=1.0,
        query_adaptive_weight_enabled=False,
        rrf_k=60,
        candidate_top_k=10,
    )
    for key, value in overrides.items():
        setattr(rag, key, value)
    return SimpleNamespace(rag=rag)


class TestFusionDispatch:
    def test_exact_id_profile_uses_calibrated(self):
        profile = build_query_profile("第8条怎么规定")
        merged = retrieve_stage.fuse_channels(
            [ev("a", 0.9)],
            [ev("b", 0.9, channel="keyword")],
            "第8条怎么规定",
            settings=_settings(),
            profile=profile,
        )
        # calibrated 只写 score，不写 rrf_score —— 这是区分两条算法的稳定不变量
        assert merged[0].score > 0
        assert all(e.rrf_score == 0.0 for e in merged)

    def test_conceptual_profile_uses_rrf(self):
        profile = build_query_profile("如何理解公司的企业文化与价值观")
        merged = retrieve_stage.fuse_channels(
            [ev("a", 0.9)],
            [ev("b", 0.9, channel="keyword")],
            "如何理解公司的企业文化与价值观",
            settings=_settings(),
            profile=profile,
        )
        assert merged[0].rrf_score > 0

    def test_no_profile_uses_rrf(self):
        merged = retrieve_stage.fuse_channels(
            [ev("a", 0.9)],
            [ev("b", 0.9, channel="keyword")],
            "第8条",
            settings=_settings(),
            profile=None,
        )
        assert merged[0].rrf_score == pytest.approx(round(1 / 61, 6))

    def test_candidate_top_k_still_applies(self):
        profile = build_query_profile("第8条")
        vector = [ev(f"v{i}", 1.0 - i / 100) for i in range(5)]
        merged = retrieve_stage.fuse_channels(
            vector,
            [],
            "第8条",
            settings=_settings(candidate_top_k=3),
            profile=profile,
        )
        assert len(merged) == 3
