"""决策链归因：把 gold 映射到 hit@5 / hit@final / dropped / unrecalled。"""

from scripts.evaluation.analyze_decision_chain import analyze, classify_gold


def _chain(chunk_id, ranks=None, drop_stage=None):
    record = {"chunk_id": chunk_id, "ranks": ranks or {}}
    if drop_stage:
        record["drop_stage"] = drop_stage
    return record


class TestClassify:
    def test_final_top5(self):
        chain = {"a": _chain("a", {"fused": 1, "final": 3})}
        assert classify_gold("a", chain) == "hit@5"

    def test_final_below_5(self):
        chain = {"a": _chain("a", {"fused": 2, "final": 9})}
        assert classify_gold("a", chain) == "hit@final"

    def test_dropped_stage(self):
        chain = {"b": _chain("b", {"recalled": 1}, drop_stage="accepted")}
        assert classify_gold("b", chain) == "dropped:accepted"

    def test_not_in_chain(self):
        assert classify_gold("z", {}) == "unrecalled"


class TestAnalyze:
    def test_buckets_by_query_kind(self):
        report = {
            "results": [
                {
                    "question": "第八条怎么规定",
                    "gold_chunk_ids": ["a"],
                    "decision_chain": [_chain("a", {"final": 2})],
                },
                {
                    "question": "如何理解企业文化与价值观",
                    "gold_chunk_ids": ["b", "c"],
                    "decision_chain": [
                        _chain("b", {"recalled": 1}, drop_stage="parent"),
                        _chain("c", {"fused": 1}, drop_stage="reranked"),
                    ],
                },
            ]
        }
        summary = analyze(report)
        assert summary["total_gold"] == 3
        exact = summary["buckets"]["exact_id"]
        conceptual = summary["buckets"]["conceptual"]
        assert exact["hit@5"] == 1
        assert conceptual["dropped:parent"] == 1
        assert conceptual["dropped:reranked"] == 1

    def test_reports_without_chain_are_counted(self):
        report = {
            "results": [
                {"question": "q", "gold_chunk_ids": ["a"], "decision_chain": []},
            ]
        }
        summary = analyze(report)
        assert summary["questions_without_chain"] == 1
        assert summary["total_gold"] == 0

    def test_questions_without_gold_are_ignored(self):
        report = {"results": [{"question": "q", "gold_chunk_ids": []}]}
        assert analyze(report)["total_gold"] == 0
