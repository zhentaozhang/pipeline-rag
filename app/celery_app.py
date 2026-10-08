"""Celery 应用构造与 worker 进程的观测初始化/回收。

只做装配：任务实现在 app/document/tasks、app/chat/tasks；worker 的共享事件循环在
app/infra/worker_loop.py。历史上这两段都长在这里，导致 document/tasks 反向依赖
celery_app、celery_app 又要 import document.dlq 注册死信信号（包级环）。
"""

from typing import Any

import structlog
from celery import Celery
from celery.schedules import crontab
from celery.signals import worker_process_init, worker_process_shutdown

from app.config import get_settings
from app.infra.worker_loop import ensure_worker_loop, run_async

logger = structlog.get_logger(__name__)

__all__ = ["celery_app", "make_celery", "run_async", "ensure_worker_loop"]


def make_celery() -> Celery:
    """创建并配置全局 Celery 实例"""
    s = get_settings()
    app = Celery(
        "pipeline_rag",
        broker=s.celery.broker_url,
        backend=s.celery.result_backend,
    )
    app.conf.update(
        task_serializer="json",
        result_serializer="json",
        accept_content=["json"],
        timezone="Asia/Shanghai",
        task_track_started=True,
        task_acks_late=True,
        worker_prefetch_multiplier=1,
        beat_schedule={
            "cleanup-orphan-documents": {
                "task": "document.cleanup_orphans",
                "schedule": crontab(hour=2, minute=0),
            },
            # P1-2: 索引对账——清理各存储孤儿文档（与 cleanup 互补：cleanup 补偿状态，reconcile 清理残留）
            "reconcile-indexes": {
                "task": "document.reconcile_indexes",
                "schedule": crontab(hour=3, minute=30),
            },
            # P3 事实记忆保留期清理（隐私数据生命周期）
            "prune-user-facts": {
                "task": "chat.prune_user_facts",
                "schedule": crontab(hour=4, minute=30),
            },
            # P0-4：僵尸轮次回收——进程崩溃导致停在 RUNNING 的轮次收敛为 FAILED
            "reap-stuck-turns": {
                "task": "chat.reap_stuck_turns",
                "schedule": crontab(minute="*/10"),
            },
            # 第三轮 #5：trace 三表保留期清理（004 遗留，retention_days 悬空）
            "cleanup-traces": {
                "task": "observability.cleanup_traces",
                "schedule": crontab(hour=5, minute=0),
            },
        },
    )
    return app


celery_app = make_celery()
# 自动发现并注册所有 celery task 模块
celery_app.autodiscover_tasks(["app.document", "app.chat"])

# 注册死信信号处理器（import 位置在 celery_app 创建之后，因 signal 绑定需要 celery_app 就绪）
import app.document.dlq  # noqa: E402, F401

# ── Worker 进程可观测性初始化 ────────────────────────────────────────
# Celery worker 是独立进程，不经过 FastAPI lifespan，需自行初始化 OTel/Langfuse
# （默认关：未启用时 init_otel/get_langfuse 均为 no-op）。


@worker_process_init.connect
def _init_worker_observability(**kwargs: Any) -> None:
    try:
        from app.observability.otel_setup import init_otel

        init_otel()  # worker 无 FastAPI app，只启用 DB/Redis/HTTPX instrumentation
    except Exception:
        logger.warning("worker otel init failed", exc_info=True)


@worker_process_shutdown.connect
def _shutdown_worker_observability(**kwargs: Any) -> None:
    try:
        from app.observability.langfuse_client import shutdown_langfuse
        from app.observability.otel_setup import shutdown_otel

        shutdown_otel()
        shutdown_langfuse()
    except Exception:
        logger.warning("worker observability shutdown failed", exc_info=True)
