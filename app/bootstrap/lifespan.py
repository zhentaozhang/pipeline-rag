"""应用生命周期：启动顺序与逆序关闭。

启动顺序：日志 → 配置自检 → OTel → 事件总线 → DB(MySQL/PG) → Redis → ES
→ Neo4j → MinIO → 渠道 → 取消监听；关闭按依赖的逆序进行。

这里只负责"编排顺序"，每一步的具体实现分别在 `app.bootstrap.startup` 与
各基础设施模块中，避免单个文件既描述顺序又描述细节。
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import structlog
from fastapi import FastAPI

from app.bootstrap.startup import (
    assert_session_user_id_column,
    cancel_subscriber,
    seed_admin_user,
    sync_knowledge_routes,
)
from app.config import get_settings

logger = structlog.get_logger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """应用生命周期管理。"""
    settings = get_settings()

    # ── 启动阶段 ──────────────────────────────────────────────────────────
    logger.info("pipeline-rag starting", env=settings.app.env)

    # B1-5 配置自检：致命组合直接拒绝启动，避免"改错 .env 后要等第一轮对话才发现"。
    # 必须早于任何外部依赖初始化，这样错误信息不会被连接失败淹没。
    from app.config.selfcheck import check_settings

    check_settings(settings).raise_if_fatal()
    logger.info(
        "settings self-check passed",
        chunk_size=settings.chunk.recursive_max_chars,
        chunk_overlap=settings.chunk.recursive_overlap_chars,
        chunk_index=settings.es.keyword_index_name,
        navigation_index=settings.es.navigation_index_name,
        route_index=settings.es.route_index_name,
        stuck_turn_timeout_minutes=settings.memory.stuck_turn_timeout_minutes,
    )

    # B1-6 生效配置摘要：脱敏后打印一份扁平配置，让"改 .env 是否生效"在启动日志里
    # 可核对（尤其 key 尾号、开关、超时、索引名等易错项），敏感字段只保留末 4 位。
    from app.config.effective import flatten_settings, summary_lines

    for line in summary_lines(flatten_settings(settings)):
        logger.info("effective config", entry=line)

    # OpenTelemetry（OTLP HTTP → Langfuse/独立后端），先于业务初始化
    from app.observability.otel_setup import init_otel

    init_otel(app)

    # 事件总线默认监听者（指标 + 结构化日志），先于业务启动注册
    from app.eventbus.listeners.metrics_listener import register_listeners

    register_listeners()

    # 数据库连接池 (MySQL + Postgres)
    from app.db.session import init_db
    from app.infra.pg import init_pg

    await init_db()
    await init_pg()
    logger.info("database pools initialized (mysql & postgres)")

    # 确保管理员用户存在（首次启动自动创建）
    await seed_admin_user()
    logger.info("admin user ensured")

    # 只读校验会话表 user_id 列是否已由迁移建立（不在运行期改 schema）
    await assert_session_user_id_column()

    # Redis（分布式锁 + Celery Broker）
    from app.infra.redis_lease import get_redis, init_redis

    await init_redis()
    logger.info("redis connected")

    # 单实例守卫检测（多实例告警）
    from app.infra.singleton_guard import register_and_detect_conflicts

    await register_and_detect_conflicts(get_redis())

    # Elasticsearch
    from app.infra.es import init_es

    await init_es()
    logger.info("elasticsearch connected")

    # 路由索引结构（幂等；ES 客户端本身不负责建业务索引）
    from app.infra.route_indexer import ensure_route_indices

    await ensure_route_indices()

    # 同步知识路由索引（一次性全量同步）
    await sync_knowledge_routes()

    # Neo4j
    if settings.neo4j.enabled:
        from app.infra.neo4j import init_neo4j

        await init_neo4j()
        logger.info("neo4j driver initialized")
    else:
        logger.info("neo4j disabled, skipping initialization")

    # MinIO
    from app.infra.minio import init_minio

    init_minio()
    logger.info("minio client initialized")

    # 飞书机器人渠道（P3-4）：长连接事件订阅
    feishu_gateway = None
    if settings.feishu.enabled:
        from app.chat.channels.feishu_client import get_gateway
        from app.chat.channels.feishu_event_handler import handle_message_event

        feishu_gateway = get_gateway()
        feishu_gateway.set_handler(handle_message_event)
        feishu_gateway.start()

    # 跨实例/跨 Worker 会话取消监听器
    cancel_task = asyncio.create_task(cancel_subscriber())

    logger.info("pipeline-rag started", host=settings.app.host, port=settings.app.port)

    from app.infra.health import mark_startup_complete

    mark_startup_complete()

    yield  # ── 应用运行中 ────────────────────────────────────────────────

    # ── 关闭阶段 ──────────────────────────────────────────────────────────
    logger.info("pipeline-rag shutting down")
    cancel_task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await cancel_task
    if feishu_gateway is not None:
        feishu_gateway.stop()

    from app.infra.es import close_es
    from app.infra.minio import close_minio
    from app.infra.neo4j import close_neo4j
    from app.infra.pg import close_pg
    from app.infra.redis_lease import close_redis

    close_minio()
    if settings.neo4j.enabled:
        await close_neo4j()
    await close_es()
    await close_redis()
    await close_pg()

    from app.db.session import close_db

    await close_db()

    # 外部 HTTP 客户端退出（重排客户端只创建不关闭时靠 GC 收尾，连接会滞留到内核超时）
    from app.rag.reranker import close_rerank_client

    await close_rerank_client()

    # 后台任务收尾：等待 fire-and-forget 任务（状态事件、延迟评估）结束，
    # 否则它们会在连接池关闭后继续运行并抛 "Event loop is closed"
    from app.common.background import drain_background

    await drain_background(timeout=5.0)

    # 可观测性退出：flush 待上报的 trace/span，避免丢失
    from app.observability.langfuse_client import shutdown_langfuse
    from app.observability.otel_setup import shutdown_otel

    shutdown_otel()
    shutdown_langfuse()
    logger.info("pipeline-rag stopped")
