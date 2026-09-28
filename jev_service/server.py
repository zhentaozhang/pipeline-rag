"""
JEV System One 本地决策微服务 FastAPI 入口
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse

try:
    from jev_service.batching import MicroBatcher
    from jev_service.judger import LocalJEVJudger
    from jev_service.model_loader import get_device, get_model_and_tokenizer, resolve_dtype
    from jev_service.schemas import SystemOneRequest, SystemOneResponse
except ImportError:
    from batching import MicroBatcher
    from judger import LocalJEVJudger
    from model_loader import get_device, get_model_and_tokenizer, resolve_dtype
    from schemas import SystemOneRequest, SystemOneResponse

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("jev_service.server")

judger: LocalJEVJudger | None = None
# 模型加载时解析一次，/health 复用。不要在每次探针里重算——resolve_dtype 会打日志，
# 被 30s 一次的 healthcheck 反复触发会把启动诊断信息淹掉。
_model_dtype: str | None = None
_batcher: MicroBatcher | None = None


def _infer_timeout_seconds() -> float:
    """单次推理硬超时。CPU 上 5 个问题一次前向可能超过 60s，允许部署侧放宽。"""
    raw = os.getenv("JEV_INFER_TIMEOUT_SECONDS", "")
    try:
        value = float(raw) if raw.strip() else 60.0
    except ValueError:
        logger.warning("JEV_INFER_TIMEOUT_SECONDS='%s' invalid, falling back to 60s", raw)
        value = 60.0
    return value if value > 0 else 60.0


def _configure_threads() -> None:
    """限制 torch 线程数，避免容器 CPU 配额下的线程超额订阅。

    容器里 `os.cpu_count()` 返回的是**宿主机**核数，而 cgroup 配额（compose 的
    `cpus: "4.0"`）才是实际可用算力。torch 默认按 os.cpu_count() 起线程，
    在 4 核配额 / 16 核宿主机上会造成严重争抢，前向耗时成倍上升。
    """
    raw = os.getenv("JEV_THREADS", "").strip()
    if not raw:
        return
    try:
        threads = int(raw)
    except ValueError:
        logger.warning("JEV_THREADS='%s' invalid, keeping torch default", raw)
        return
    if threads <= 0:
        return
    try:
        import torch

        torch.set_num_threads(threads)
        logger.info("JEV torch thread count limited to %d", threads)
    except Exception as exc:
        logger.warning("failed to set torch thread count: %s", exc)


def _log_runtime_diagnostics() -> None:
    """打印决定推理性能的环境事实：CI 上决策门禁超时的取证都依赖这几行日志。"""
    try:
        import torch

        torch_version = torch.__version__
        threads = torch.get_num_threads()
        interop = torch.get_num_interop_threads()
        try:
            capability = torch.backends.cpu.get_cpu_capability()
        except Exception:
            capability = "unknown"
    except Exception as exc:  # 仅用于诊断，失败不应阻断启动
        logger.warning("failed to read torch runtime diagnostics: %s", exc)
        return
    device = get_device()
    logger.info(
        "JEV runtime: torch=%s device=%s dtype=%s cpu_capability=%s num_threads=%d num_interop=%d os_cpu_count=%s",
        torch_version,
        device,
        resolve_dtype(device),
        capability,
        threads,
        interop,
        os.cpu_count(),
    )


@asynccontextmanager
async def lifespan(app: FastAPI):
    global judger, _batcher
    logger.info("Initializing JEV service...")
    _configure_threads()
    _log_runtime_diagnostics()
    global _model_dtype
    model, tokenizer = get_model_and_tokenizer()
    device = get_device()
    _model_dtype = str(resolve_dtype(device)).replace("torch.", "")
    judger = LocalJEVJudger(model=model, tokenizer=tokenizer, device=device)

    # 微批调度：替代原先的全局锁（队列化 + 可观测），默认**不合并**——实测在 MPS 上
    # 合并无吞吐收益（prefill 计算量不变，8 行已是 809ms/行，16 行掉到 1270ms/行），
    # 只有 GPU（A100 级）批处理才值得把 JEV_BATCH_MAX/WINDOW 调大。
    window_ms = float(os.getenv("JEV_BATCH_WINDOW_MS", "0") or 0)
    max_batch = int(os.getenv("JEV_BATCH_MAX", "1") or 1)
    _batcher = MicroBatcher(
        run=lambda batch: judger.judge_entries_multi(batch),
        window_ms=window_ms,
        max_batch=max_batch,
    )
    await _batcher.start()
    logger.info("JEV micro-batcher started (window_ms=%.0f, max_batch=%d)", window_ms, max_batch)

    # 预热前向推理，初始化 CUDA/MPS 显存分配器并预热 PyTorch 算子，消除首次真实请求的 500ms 冷启动延迟
    try:
        logger.info("Warming up JEV inference engine...")
        judger.judge_noul(state="warmup", instructions="warmup")
        logger.info("JEV inference engine warmed up successfully.")
    except Exception as exc:
        logger.warning("JEV warmup warning (non-fatal): %s", exc)

    logger.info("JEV service initialized and ready to serve.")
    yield
    if _batcher is not None:
        await _batcher.close()
    logger.info("JEV service shutting down.")


app = FastAPI(
    title="JEV System One Local Decision Service",
    description="开源免费 System 1 判断模型服务，基于单 Pass Logits 抽取，无需自回归文本生成。",
    version="1.0.0",
    lifespan=lifespan,
)


@app.get("/health")
async def health_check():
    model_name = os.getenv("JEV_MODEL", "Qwen/Qwen2.5-1.5B-Instruct")
    is_ready = judger is not None
    device = get_device()
    payload = {
        "status": "healthy" if is_ready else "initializing",
        "service": "jev-service",
        "model": model_name,
        "device": device,
        "dtype": _model_dtype or str(resolve_dtype(device)).replace("torch.", ""),
    }
    # 初始化中返回 503，确保 Docker/K8s 探针（如 curl -f）准确感知准备状态，防止过早接收流量
    return JSONResponse(status_code=200 if is_ready else 503, content=payload)


@app.post("/v1/systemone", response_model=SystemOneResponse)
async def system_one(request: SystemOneRequest):
    if judger is None or _batcher is None:
        raise HTTPException(status_code=503, detail="JEV Judger not initialized yet.")

    # 防御性负载校验，防止超大请求导致长时间锁占用或内存膨胀
    if len(request.questions) > 50:
        raise HTTPException(
            status_code=400,
            detail=f"Too many questions in single request (max 50, got {len(request.questions)})",
        )
    if len(request.state) > 50000:
        raise HTTPException(
            status_code=400,
            detail=f"State payload too large (max 50,000 chars, got {len(request.state)})",
        )

    t0 = time.perf_counter()
    infer_timeout = _infer_timeout_seconds()
    try:
        # 交给微批调度器：同窗口内的并发请求合并成一次前向，硬超时兜底防挂起
        answers = await asyncio.wait_for(
            _batcher.submit(request.state, request.questions), timeout=infer_timeout
        )
        duration_ms = (time.perf_counter() - t0) * 1000
        if duration_ms > infer_timeout * 1000 * 0.5:
            logger.warning(
                "JEV inference slow: %.0fms (timeout=%.0fs, questions=%d)",
                duration_ms,
                infer_timeout,
                len(request.questions),
            )
        return SystemOneResponse(
            answers=answers,
            latency_ms=round(duration_ms, 2),
            model=request.model or "jev-local",
        )
    except TimeoutError:
        logger.error(
            "JEV inference timed out after %.0f seconds (questions=%d, state_chars=%d)",
            infer_timeout,
            len(request.questions),
            len(request.state),
        )
        raise HTTPException(
            status_code=504,
            detail=f"JEV decision execution timed out ({infer_timeout:.0f}s)",
        ) from None
    except Exception as exc:
        logger.exception("Error executing JEV decision: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc)) from exc


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("server:app", host="0.0.0.0", port=8080, log_level="info")
