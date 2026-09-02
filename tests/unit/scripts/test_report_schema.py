"""评测报告统一口径（scripts/evaluation/report_schema.py）。"""

from scripts.evaluation.report_schema import canonical_report, compare_canonical


class TestCanonicalReport:
    def test_prefers_ids_metric(self):
        canonical = canonical_report(
            {"recall_at_5": 0.80, "recall_at_5_ids": 0.85, "mrr": 0.9, "mrr_ids": 0.84}
        )
        assert canonical["metrics"]["recall@5"] == 0.85
        assert canonical["metrics"]["mrr"] == 0.84

    def test_falls_back_when_ids_missing(self):
        canonical = canonical_report({"recall_at_5": 0.80})
        assert canonical["metrics"]["recall@5"] == 0.80

    def test_missing_metric_is_none(self):
        canonical = canonical_report({})
        assert canonical["metrics"]["mrr"] is None

    def test_latency_mapping(self):
        canonical = canonical_report({"latency_retrieval_p50_ms": 742.6})
        assert canonical["latency"]["retrieval_p50_ms"] == 742.6
        assert canonical["latency"]["retrieval_p95_ms"] is None

    def test_none_input_is_safe(self):
        canonical = canonical_report(None)
        assert all(value is None for value in canonical["metrics"].values())


class TestCompare:
    def test_delta_and_direction(self):
        rows = compare_canonical({"recall_at_5_ids": 0.80}, {"recall_at_5_ids": 0.83})
        recall = next(r for r in rows if r["metric"] == "recall@5")
        assert recall["delta"] == 0.03
        assert recall["direction"] == "up"

    def test_insufficient_sample_marks_delta_none(self):
        rows = compare_canonical({"recall_at_5_ids": 0.80}, {})
        recall = next(r for r in rows if r["metric"] == "recall@5")
        assert recall["delta"] is None
        assert "direction" not in recall
