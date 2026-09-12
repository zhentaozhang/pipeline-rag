"""FastAPI 应用组装：中间件顺序、路由注册、系统端点、异常处理。

中间件顺序是有语义的：Starlette 后注册的先执行，因此 `request_id_middleware`
必须最后 add，才能位于最外层、给包括 413 在内的所有响应注入 X-Request-ID。
这条约束以前只写在 main.py 的注释里，现在连同顺序一起集中在这里。
"""

from __future__ import annotations

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app import __version__
from app.bootstrap.lifespan import lifespan
from app.config import get_settings


def _register_middlewares(app: FastAPI) -> None:
    """按"外层→内层"的逆序注册中间件。"""
    settings = get_settings()

    # ── 中间件 ────────────────────────────────────────────────────────────
    cors_origins = settings.app.cors_origins
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_credentials="*" not in cors_origins,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    # 自动认证中间件：APP_API_KEY 非空时拦截 /api/chat/** 请求
    if settings.app.api_key:
        from app.api.admin_auth import chat_auth_middleware

        app.middleware("http")(chat_auth_middleware)

    # 聊天端身份中间件：多租户开启时校验 JWT，建立请求级租户上下文
    from app.api.auth import identity_middleware

    app.middleware("http")(identity_middleware)

    # 自动认证中间件：拦截 /manage/** 所有请求
    from app.api.admin_auth import auth_middleware_for_manage, preview_mode_middleware

    app.middleware("http")(auth_middleware_for_manage)
    app.middleware("http")(preview_mode_middleware)

    # Redis 滑动窗口限流（/api/chat/, /admin/auth/, /manage/）
    if settings.rate_limit.enabled:
        from app.infra.rate_limiter import rate_limit_middleware

        app.middleware("http")(rate_limit_middleware)

    # 读取 OTel server span 的 trace_id 挂到 request.state（业务层复用 → OTel/应用同 trace）
    from app.observability.otel_setup import otel_trace_context_middleware

    app.middleware("http")(otel_trace_context_middleware)

    # 请求体大小上限：先看 Content-Length 再解析，避免一个 10GB 的 POST
    # 把进程内存打挂（历史上全仓没有任何 Content-Length 检查）。
    # 用 add_middleware 而不是 @app.middleware("http")：后者基于 BaseHTTPMiddleware，
    # 其 call_next 在 TaskGroup 里跑，会把读取 body 时的超限异常包成 ExceptionGroup。
    # 注册在 request_id 之前 = 位于其内层，这样 413 响应仍带 X-Request-ID。
    from app.infra.body_limit import BodyLimitMiddleware

    app.add_middleware(BodyLimitMiddleware)

    # Request ID 中间件：置于最外层，保证所有请求和错误响应均注入 X-Request-ID。
    # 注意 Starlette 是"后注册的先执行"，所以它必须是这里最后一个 add。
    from app.infra.middleware import request_id_middleware

    app.middleware("http")(request_id_middleware)


def _register_system_endpoints(app: FastAPI) -> None:
    """根路径与 /metrics。

    定义在工厂内部：若挂到模块级 app 实例上，改用 `uvicorn --factory
    app.main:create_app` 启动时这两个路由会静默消失（双入口陷阱）。
    """
    from app.api.schemas.health import RootInfo

    @app.get("/", tags=["system"], response_model=RootInfo)
    async def root() -> JSONResponse:
        """根路径：返回服务基本信息（便于 Docker/K8s 健康探测）"""
        return JSONResponse(
            {
                "name": "pipeline-rag",
                "version": __version__,
                "status": "ok",
            }
        )

    @app.get(
        "/metrics",
        tags=["system"],
        responses={
            200: {"content": {"text/plain": {}}, "description": "Prometheus 文本格式指标"},
            403: {"description": "未配置 token 且非本机访问"},
        },
    )
    async def metrics(request: Request) -> Response:
        """Prometheus 指标暴露端点（可选 Bearer 鉴权 + 多进程聚合）"""
        from app.observability.prometheus import metrics_response

        return metrics_response(request)


def create_app() -> FastAPI:
    """工厂函数，创建并配置 FastAPI 实例"""
    settings = get_settings()

    app = FastAPI(
        title="Pipeline RAG",
        description="Enterprise-grade AI Agent + RAG platform built with FastAPI and LangGraph. "
        "Provides streaming conversation, RAG retrieval, document processing pipeline, "
        "ReAct agent with web search, and full observability.",
        version=__version__,
        docs_url="/docs" if settings.app.debug else None,
        redoc_url="/redoc" if settings.app.debug else None,
        lifespan=lifespan,
    )

    _register_middlewares(app)

    # ── 路由注册 ──────────────────────────────────────────────────────────
    from app.api.health import router as health_router
    from app.api.router import api_router

    app.include_router(health_router)
    app.include_router(api_router)

    _register_system_endpoints(app)

    # ── 全局异常处理 ──────────────────────────────────────────────────────
    from app.api.exception_handlers import register_exception_handlers

    register_exception_handlers(app)

    return app
