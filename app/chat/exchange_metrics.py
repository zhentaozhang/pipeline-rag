"""exchange 级指标的统一收尾：计数与减 Gauge 合成一个幂等调用，由 finally 保证只减一次。"""

from __future__ import annotations

from typing import Any

import structlog

from app.observability.metrics import ACTIVE_EXCHANGES, EXCHANGE_TOTAL

logger = structlog.get_logger(__name__)

_CLOSED_FLAG = "_exchange_metrics_closed"


def close_exchange_metrics(task: Any) -> None:
    """幂等收尾：递增完成数并释放活跃 Gauge。重复调用只生效一次。"""
    if task is None:
        return
    if getattr(task, _CLOSED_FLAG, False):
        return
    try:
        setattr(task, _CLOSED_FLAG, True)
    except Exception:  # pragma: no cover - task 若是 slots-like 对象
        logger.debug("exchange_metrics_flag_unsettable", exc_info=True)
        return
    EXCHANGE_TOTAL.inc()
    ACTIVE_EXCHANGES.dec()
