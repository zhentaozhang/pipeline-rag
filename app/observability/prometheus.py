"""Prometheus 指标暴露（带鉴权与多进程聚合）。

鉴权默认限本机/内网，APP_METRICS_AUTH_TOKEN 可开启 Bearer；多进程走 MultiProcessCollector。
由来见 docs/engineering-notes.md「app/observability/prometheus.py」。
"""

from __future__ import annotations

import hmac
import os

from fastapi import Request, Response
from fastapi.responses import PlainTextResponse

from app.config import get_settings

CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"


def _multiproc_dir() -> str | None:
    # 小写形式是 prometheus_client 自身历史支持的名字，两者需都认。
    path = os.getenv("PROMETHEUS_MULTIPROC_DIR") or os.getenv("prometheus_multiproc_dir")  # noqa: SIM112
    return path or None


def _authorized(request: Request, expected: str) -> bool:
    """常量时间比较，避免 token 逐字节比较产生时序侧信道"""
    supplied = ""
    header = request.headers.get("authorization", "")
    if header.lower().startswith("bearer "):
        supplied = header[7:].strip()
    if not supplied:
        supplied = request.query_params.get("token", "")
    return bool(supplied) and hmac.compare_digest(supplied, expected)


def _is_loopback(client_host: str | None) -> bool:
    return client_host in {"127.0.0.1", "::1", "localhost", "testclient"}


def render_metrics() -> bytes:
    """生成指标快照：多进程目录存在时聚合全部 worker，否则用默认注册表"""
    from prometheus_client import REGISTRY, CollectorRegistry, generate_latest, multiprocess

    multiproc_dir = _multiproc_dir()
    if multiproc_dir and os.path.isdir(multiproc_dir):
        registry = CollectorRegistry()
        multiprocess.MultiProcessCollector(registry)
        return generate_latest(registry)
    return generate_latest(REGISTRY)


def metrics_response(request: Request) -> Response:
    token = get_settings().app.metrics_auth_token

    if token:
        if not _authorized(request, token):
            return PlainTextResponse("forbidden", status_code=403)
    elif not _is_loopback(request.client.host if request.client else None):
        # 未配置 token 且来自非本机：拒绝，避免公网裸奔
        return PlainTextResponse(
            "metrics endpoint requires APP_METRICS_AUTH_TOKEN for non-local access",
            status_code=403,
        )

    return PlainTextResponse(render_metrics(), media_type=CONTENT_TYPE)
