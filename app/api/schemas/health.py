"""健康检查响应模型（只用于生成 OpenAPI schema）。

端点仍手搓 JSONResponse 以便返回 200/503；payload 构造点在
app/infra/health.py::_refresh_health，两处必须同步；缘由见
docs/engineering-notes.md「app/api/schemas/health.py」。
"""

from __future__ import annotations

from typing import Any

from app.api.schemas.response import CamelModel

__all__ = [
    "CircuitBreakerStatus",
    "DependencyStatus",
    "DependenciesResponse",
    "HealthCheckDetail",
    "HealthResponse",
    "LivenessResponse",
    "RootInfo",
    "StartupResponse",
]


class HealthCheckDetail(CamelModel):
    """单个依赖探测结果。

    `status` 取值：`up` / `down` / `error` / `not_initialized`。
    """

    status: str
    error: str | None = None


class CircuitBreakerStatus(CamelModel):
    name: str
    state: str
    failure_count: int | None = None


class HealthResponse(CamelModel):
    """`/health` 与 `/health/readiness` 的完整 payload。"""

    status: str
    startup_complete: bool = False
    checks: dict[str, Any] = {}
    circuit_breakers: list[Any] = []


class StartupResponse(CamelModel):
    """`/health/startup`：未就绪时只有两个字段，就绪后返回完整 payload。"""

    status: str
    startup_complete: bool = False
    checks: dict[str, Any] | None = None
    circuit_breakers: list[Any] | None = None


class LivenessResponse(CamelModel):
    status: str


class DependencyStatus(CamelModel):
    name: str
    status: str
    error: str | None = None


class DependenciesResponse(CamelModel):
    """`/health/dependencies`：把 `checks` 摊平成数组，方便 Dashboard 表格渲染。"""

    status: str
    startup_complete: bool = False
    dependencies: list[DependencyStatus] = []
    circuit_breakers: list[Any] = []


class RootInfo(CamelModel):
    """`GET /` 的响应：服务基本信息，供 Docker/K8s 探测与人工自查。"""

    name: str
    version: str
    status: str
