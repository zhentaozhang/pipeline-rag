"""P0-3 回归：ACTIVE_EXCHANGES 必须成对增减。

现状缺陷（docs/backend-pipeline-audit.md 0.1#3）：
- app/chat/service_executor.py:105 ACTIVE_EXCHANGES.inc()；
- 唯一 dec 在 :559-560，位于 yield DONE(:536-538) 之后，且 :377-382 有提前 return。
=> 提前结束/异常/客户端断连都让 Gauge 只增不减。
"""

import inspect

from app.chat import exchange_metrics
from app.chat.service_executor import execute_stream


def test_close_exchange_metrics_is_idempotent(monkeypatch):
    counter = {"dec": 0, "total": 0}

    class _Gauge:
        def inc(self):
            raise AssertionError("close 不应再 inc")

        def dec(self):
            counter["dec"] += 1

    class _Counter:
        def inc(self):
            counter["total"] += 1

    monkeypatch.setattr(exchange_metrics, "ACTIVE_EXCHANGES", _Gauge())
    monkeypatch.setattr(exchange_metrics, "EXCHANGE_TOTAL", _Counter())

    task = type("T", (), {})()
    exchange_metrics.close_exchange_metrics(task)
    exchange_metrics.close_exchange_metrics(task)
    assert counter["dec"] == 1, "同一轮 exchange 只能 dec 一次"
    assert counter["total"] == 1


def test_execute_stream_wires_guard_in_finally():
    """指标收尾必须由 finally/上下文保证，不能躺在 yield 之后。"""
    src = inspect.getsource(execute_stream)
    assert "close_exchange_metrics(task)" in src, "execute_stream 必须调用统一收尾函数"
    assert "EXCHANGE_TOTAL.inc()" not in src, "计数统一由 close_exchange_metrics 负责，不应重复 inc"
