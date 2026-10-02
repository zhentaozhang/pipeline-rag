"""安全检测层枚举（SafetyMode / ToolRisk）。

熔断器状态 CircuitState 不在这里：它属于 app/infra/circuit_breaker.py。
"""

from __future__ import annotations

from enum import StrEnum


def _safety_mode_from_string(
    value: str,
) -> SafetyMode:
    """将字符串转换为 SafetyMode 枚举"""
    mapping = {
        "fail_close": SafetyMode.FAIL_CLOSE,
        "fail_open": SafetyMode.FAIL_OPEN,
        "monitor": SafetyMode.MONITOR,
    }
    return mapping.get(value, SafetyMode.FAIL_CLOSE)


class SafetyMode(StrEnum):
    """安全检测模式"""

    FAIL_CLOSE = "fail_close"
    FAIL_OPEN = "fail_open"
    MONITOR = "monitor"


class ToolRisk(StrEnum):
    """工具风险等级"""

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"
