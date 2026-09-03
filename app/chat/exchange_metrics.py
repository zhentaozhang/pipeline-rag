"""exchange 级指标的统一收尾。

背景（docs/backend-pipeline-audit.md 0.1#3）：
ACTIVE_EXCHANGES.inc() 在 execute_stream 入口必达，而对应的 dec() 原本落在
yield DONE 之后、且提前 return 分支（turn_stopped）完全跳过 —— 于是 Gauge 只增不减。

这里把「计数与减 Gauge」收敛成一个幂等调用，由 finally 保证执行：
同一轮 exchange 无论正常结束、提前 return、异常还是生成器被关闭，都只减一次。
"""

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