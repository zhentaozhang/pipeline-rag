"""进程级日志配置：stdlib root handler + structlog 管线。

uvicorn 新版默认 log_config 不配置 root logger，structlog 的 stdlib LoggerFactory
事件 propagate 到 root 无 handler，INFO 会被静默丢弃（018 实证：API 进程
structlog 0 输出，排查全靠 trace 落库）。因此这里显式配置 root handler，并使用
WriteLoggerFactory 直写 stdout。
"""

from __future__ import annotations

import logging as _logging
from typing import cast

import structlog
import structlog.stdlib

from app.config import get_settings

_RENDERER: structlog.typing.Processor | None = None


def _render(logger: object, method_name: str, event_dict: structlog.typing.EventDict) -> str:
    """按需选择渲染器：import 期不读配置，只缓存渲染器实例。

    历史实现在 structlog.configure(...) 里直接读 settings，导致配置有错时最先炸的是日志层，
    细节见 docs/engineering-notes.md「app/bootstrap/logging.py」。"""
    global _RENDERER
    if _RENDERER is None:
        try:
            debug = get_settings().app.debug
        except Exception:  # 配置有问题时降级为 JSON，别在日志层抛
            debug = False
        _RENDERER = (
            structlog.dev.ConsoleRenderer() if debug else structlog.processors.JSONRenderer()
        )
    result = _RENDERER(logger, method_name, event_dict)
    # Processor 的返回类型是 Mapping | str | bytes | bytearray | tuple，但
    # 两个具体渲染器都返回 str（ConsoleRenderer/JSONRenderer）。
    return cast("str", result)


def configure_logging() -> None:
    """配置 stdlib root logger 与 structlog。进程内重复调用是幂等的。"""
    if not _logging.getLogger().handlers:
        _logging.basicConfig(level=_logging.INFO, format="%(levelname)s:%(name)s:%(message)s")

    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.stdlib.add_log_level,
            structlog.processors.TimeStamper(fmt="iso"),
            _render,
        ],
        wrapper_class=structlog.stdlib.BoundLogger,
        context_class=dict,
        # 018: stdlib LoggerFactory 依赖 root handler，uvicorn 默认 log_config
        # 不配 root -> INFO 静默丢弃。WriteLoggerFactory 原生写 stdout（不依赖 logging）。
        logger_factory=structlog.WriteLoggerFactory(),
        cache_logger_on_first_use=True,
    )
