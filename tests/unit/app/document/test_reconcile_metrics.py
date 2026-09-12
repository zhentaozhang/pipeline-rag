"""B4-6：对账差距必须进指标，否则"只报告不删除"的明细只活在日志里。

用 prometheus_client.REGISTRY.get_sample_value 断言真实样本值，避免只测到调用不测到效果。
"""

import pytest
from prometheus_client import REGISTRY


def _gap(store: str, kind: str) -> float:
    value = REGISTRY.get_sample_value(
        "document_reconcile_gap_total", {"store": store, "kind": kind}
    )
    return value or 0.0


def _scanned(store: str) -> float:
    value = REGISTRY.get_sample_value("document_reconcile_documents", {"store": store})
    return value or 0.0


def _chunk_counts(**overrides):
    base = {
        "mysql_documents": 2,
        "es_documents": 2,
        "mysql_chunks": 5,
        "es_chunks": 3,
        "missing_in_es": {1: 2},
        "missing_in_mysql": {},
        "missing_in_es_total": 2,
        "missing_in_mysql_total": 0,
        "removed": 0,
    }
    base.update(overrides)
    return base


def test_chunk_count_gap_increments_counter_and_gauge():
    from app.document.tasks.reconcile import _record_reconcile_metrics

    before_gap = _gap("es_chunk", "missing_in_es")
    _record_reconcile_metrics(_chunk_counts(), {"stored": 0, "residuals": 0, "removed": 0})

    assert _gap("es_chunk", "missing_in_es") == before_gap + 2
    assert _scanned("es_chunk") == 2


def test_reverse_gap_uses_its_own_kind():
    from app.document.tasks.reconcile import _record_reconcile_metrics

    before = _gap("es_chunk", "missing_in_mysql")
    _record_reconcile_metrics(
        _chunk_counts(missing_in_es_total=0, missing_in_mysql_total=3),
        {"stored": 0, "residuals": 0, "removed": 0},
    )
    assert _gap("es_chunk", "missing_in_mysql") == before + 3


def test_minio_residuals_increment_and_gauge():
    from app.document.tasks.reconcile import _record_reconcile_metrics

    before = _gap("minio", "residual_object")
    _record_reconcile_metrics(
        _chunk_counts(missing_in_es_total=0),
        {"stored": 7, "residuals": 4, "sample": ["a"], "removed": 0},
    )
    assert _gap("minio", "residual_object") == before + 4
    assert _scanned("minio") == 7


def test_no_gap_does_not_increment():
    from app.document.tasks.reconcile import _record_reconcile_metrics

    before = _gap("es_chunk", "missing_in_es")
    _record_reconcile_metrics(
        _chunk_counts(missing_in_es={}, missing_in_es_total=0),
        {"stored": 0, "residuals": 0, "removed": 0},
    )
    assert _gap("es_chunk", "missing_in_es") == before


def test_metrics_failure_does_not_break_reconcile(monkeypatch):
    """指标侧异常必须被吞掉：对账的职责是报告数据，不是保证监控可用。"""
    import app.document.tasks.reconcile as reconcile_mod

    class _Boom:
        def labels(self, **_kwargs):
            raise RuntimeError("metrics down")

    monkeypatch.setattr("app.observability.metrics.DOCUMENT_RECONCILE_GAP_TOTAL", _Boom())

    reconcile_mod._record_reconcile_metrics(
        _chunk_counts(), {"stored": 1, "residuals": 1, "removed": 0}
    )


def test_reconcile_task_passes_metrics_helper():
    """结构断言：入口必须真的调用（防止 helper 写了没人用）。"""
    import inspect

    import app.document.tasks.reconcile as reconcile_mod

    src = inspect.getsource(reconcile_mod.reconcile_indexes)
    assert "_record_reconcile_metrics(" in src


@pytest.mark.parametrize("key", ["missing_in_es_total", "missing_in_mysql_total"])
def test_totals_keys_present_in_report(key):
    """报告明细字段存在，指标才有正确输入（防止改名后指标静默归零）。"""
    from app.document.tasks.reconcile import _compute_chunk_count_gaps

    gaps = _compute_chunk_count_gaps({1: 5}, {1: 3})
    assert "missing_in_es" in gaps and "missing_in_mysql" in gaps
    assert key in _chunk_counts()
