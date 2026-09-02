"""发布门禁 gate_check：缺指标/模拟数据必须 FAIL，0.0 不能被当成"没填"。

回归背景：旧实现给 refusal/faithfulness/coverage 各配了兜底常量（0.96/0.92/1.0），
报告缺字段时门禁照样绿 —— 它验证的是常量。这里锁死"缺即失败"的行为。
"""

import json

import pytest

from scripts.evaluation.gate_check import MissingMetricError, parse_report_metrics, run_gate_check

_FULL = {
    "recall_at_final_k_ids": 0.94,
    "refusal_accuracy": 1.0,
    "faithfulness": 0.91,
    "coverage_rate": 0.99,
}


def _write(tmp_path, payload):
    p = tmp_path / "report.json"
    p.write_text(json.dumps(payload), encoding="utf-8")
    return p


def _report(**overrides):
    """真实 runner 的形状：顶层 provenance + averages。"""
    payload = {
        "provenance": {"judge_model": "unit-test", "variant": "custom"},
        "averages": dict(_FULL),
    }
    payload.update(overrides)
    return payload


def test_parses_all_four_metrics(tmp_path):
    """返回值用内部键名 recall（对外展示叫 Recall@Final_K），其余三项同名。"""
    metrics = parse_report_metrics(_write(tmp_path, _report()))
    expected = {k: v for k, v in _FULL.items() if k != "recall_at_final_k_ids"}
    expected["recall"] = _FULL["recall_at_final_k_ids"]
    assert metrics == pytest.approx(expected)


@pytest.mark.parametrize(
    "missing",
    ["recall_at_final_k_ids", "refusal_accuracy", "faithfulness", "coverage_rate"],
)
def test_missing_metric_raises_instead_of_using_default(tmp_path, missing):
    payload = {k: v for k, v in _FULL.items() if k != missing}
    with pytest.raises(MissingMetricError):
        parse_report_metrics(_write(tmp_path, _report(averages=payload)))


def test_zero_is_a_real_measurement_not_a_missing_value(tmp_path):
    """0.0 必须原样保留：旧实现的 `or 0.92` 会把 0 分当成没填。"""
    payload = dict.fromkeys(_FULL, 0.0)
    metrics = parse_report_metrics(_write(tmp_path, _report(averages=payload)))
    assert metrics["faithfulness"] == 0.0
    assert metrics["coverage_rate"] == 0.0


@pytest.mark.parametrize("marker", ["simulated", "mock", "demo", "synthetic"])
def test_simulated_reports_are_rejected(tmp_path, marker):
    p = _write(tmp_path, {"metadata": {"provenance": marker}, "averages": dict(_FULL)})
    with pytest.raises(MissingMetricError):
        parse_report_metrics(p)


def test_report_without_provenance_is_rejected(tmp_path):
    """历史模拟报告就没有 provenance 字段 —— 只查"含 simulated 字样"会漏掉它。"""
    p = _write(tmp_path, {"averages": dict(_FULL)})
    with pytest.raises(MissingMetricError):
        parse_report_metrics(p)


def test_runner_style_top_level_provenance_is_accepted(tmp_path):
    """runner.py 把 provenance 写顶层 dict（不是 metadata），必须认。"""
    metrics = parse_report_metrics(_write(tmp_path, _report()))
    assert metrics["recall"] == pytest.approx(_FULL["recall_at_final_k_ids"])


def test_real_report_passes_gate(tmp_path):
    p = _write(tmp_path, _report())
    assert run_gate_check(str(p), 0.90, 0.95, 0.88, 0.98) == 0


def test_missing_metric_exits_nonzero(tmp_path):
    p = _write(tmp_path, _report(averages={"recall_at_final_k_ids": 0.99}))
    assert run_gate_check(str(p), 0.90, 0.95, 0.88, 0.98) == 1


def test_below_threshold_exits_nonzero(tmp_path):
    payload = dict(_FULL, recall_at_final_k_ids=0.60)
    p = _write(tmp_path, _report(averages=payload))
    assert run_gate_check(str(p), 0.90, 0.95, 0.88, 0.98) == 1


def test_missing_report_file_exits_nonzero(tmp_path):
    assert run_gate_check(str(tmp_path / "nope.json"), 0.90, 0.95, 0.88, 0.98) == 1
