"""安全检测层异常。

CircuitBreakerException 的真身在 app/infra/circuit_breaker.py —— 熔断器是 infra 原语，
状态与异常必须和熔断器同模块，否则 infra 要反向 import safety（形成包级环）。
这里保留 re-export，历史 `from app.safety.exceptions import CircuitBreakerException`
的调用点不必改动；新代码请直接从 app.infra.circuit_breaker 导入。
"""

from app.infra.circuit_breaker import CircuitBreakerException

__all__ = ["CircuitBreakerException"]
