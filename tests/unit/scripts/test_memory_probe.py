"""记忆侧基线探针（纯函数）：把「记忆提供了什么」量出来，作为重构前后对照。"""

import json

from scripts.evaluation.memory_probe import (
    build_probe_row,
    load_cases,
    percentile,
    summarize_probe,
)


def test_percentile_handles_empty_and_single():
    assert percentile([], 0.95) is None
    assert percentile([7.0], 0.95) == 7.0


def test_percentile_interpolates():
    values = [1.0, 2.0, 3.0, 4.0, 5.0]
    assert percentile(values, 0.5) == 3.0
    assert percentile(values, 0.0) == 1.0
    assert percentile(values, 1.0) == 5.0
    assert percentile(values, 0.25) == 2.0


def test_build_probe_row_reports_missing_items_case_insensitively():
    case = {
        "id": "c1",
        "conversation_id": "conv-1",
        "expect_facts": ["PostgreSQL", "团队三人"],
        "expect_constraints": ["回答要简洁"],
    }
    row = build_probe_row(
        case,
        prompt_text="我们用的是 postgresql；回答要简洁",
        latency_ms=12.345,
    )
    assert row["id"] == "c1"
    assert row["conversation_id"] == "conv-1"
    assert row["missing_facts"] == ["团队三人"]
    assert row["missing_constraints"] == []
    assert row["load_latency_ms"] == 12.35
    assert row["prompt_tokens"] > 0


def test_build_probe_row_falls_back_to_conversation_id_as_id():
    row = build_probe_row({"conversation_id": "conv-9"}, prompt_text="", latency_ms=0.0)
    assert row["id"] == "conv-9"
    assert row["prompt_tokens"] == 0
    assert row["missing_facts"] == []


def test_summarize_probe_aggregates_recall_and_tokens():
    rows = [
        {
            "expected_facts": ["a", "b"],
            "missing_facts": ["b"],
            "expected_constraints": ["简洁"],
            "missing_constraints": [],
            "prompt_tokens": 100,
            "load_latency_ms": 10.0,
        },
        {
            "expected_facts": ["c"],
            "missing_facts": [],
            "expected_constraints": ["简洁", "中文"],
            "missing_constraints": ["中文"],
            "prompt_tokens": 300,
            "load_latency_ms": 30.0,
        },
    ]
    out = summarize_probe(rows)
    assert out["cases"] == 2
    assert out["fact_recall"] == round(1 - 1 / 3, 4)
    assert out["constraint_recall"] == round(1 - 1 / 3, 4)
    assert out["prompt_tokens_avg"] == 200.0
    assert out["prompt_tokens_p95"] == 290.0
    assert out["load_latency_ms_p50"] == 20.0


def test_summarize_probe_handles_empty_rows():
    out = summarize_probe([])
    assert out["cases"] == 0
    assert out["fact_recall"] is None
    assert out["constraint_recall"] is None


def test_summarize_probe_without_expectations_returns_none_recall():
    out = summarize_probe([{"expected_facts": [], "missing_facts": [], "prompt_tokens": 5}])
    assert out["fact_recall"] is None
    assert out["constraint_recall"] is None


def test_load_cases_accepts_list_and_object_and_skips_rows_without_session(tmp_path):
    path = tmp_path / "cases.json"
    path.write_text(
        json.dumps(
            {
                "cases": [
                    {"id": "a", "conversation_id": "conv-a"},
                    {"id": "b"},
                ]
            }
        ),
        encoding="utf-8",
    )
    cases = load_cases(str(path))
    assert [c["id"] for c in cases] == ["a"]

    flat = tmp_path / "flat.json"
    flat.write_text(json.dumps([{"conversation_id": "conv-b"}]), encoding="utf-8")
    assert load_cases(str(flat))[0]["conversation_id"] == "conv-b"


def test_load_cases_rejects_non_list(tmp_path):
    path = tmp_path / "bad.json"
    path.write_text(json.dumps({"cases": {"id": "a"}}), encoding="utf-8")
    try:
        load_cases(str(path))
    except ValueError as e:
        assert "cases" in str(e)
    else:  # pragma: no cover - 断言失败路径
        raise AssertionError("expected ValueError")
