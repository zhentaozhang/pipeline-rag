"""
JEV 基础模型加载器与单例管理器
"""

import logging
import os

import torch
from transformers import AutoModelForCausalLM, AutoTokenizer

try:
    from jev_service.dtype_policy import (
        FP32_MIN_MEMORY_GB,
        choose_cpu_dtype_name,
        choose_dtype_name,
        cpu_supports_bfloat16,
        normalize_dtype_name,
    )
except ImportError:  # 容器内以 /app 为根目录直接运行 server.py 时
    from dtype_policy import (
        FP32_MIN_MEMORY_GB,
        choose_cpu_dtype_name,
        choose_dtype_name,
        cpu_supports_bfloat16,
        normalize_dtype_name,
    )

logger = logging.getLogger("jev_service.model_loader")

_tokenizer = None
_model = None
_device = None


def get_device() -> str:
    global _device
    if _device is not None:
        return _device
    env_dev = os.getenv("JEV_DEVICE", "").strip().lower()
    if env_dev in ("cpu", "cuda", "mps"):
        _device = env_dev
    elif torch.cuda.is_available():
        _device = "cuda"
    elif torch.backends.mps.is_available():
        _device = "mps"
    else:
        _device = "cpu"
    logger.info("JEV service running on device: %s", _device)
    return _device


def _ensure_cache_dir() -> str | None:
    """
    检查缓存目录写权限（特别防御 Docker 挂载数据卷为 root 用户导致非 root appuser 写入 PermissionError）
    """
    hf_home = os.getenv("HF_HOME") or "/data/cache"
    try:
        os.makedirs(hf_home, exist_ok=True)
        test_file = os.path.join(hf_home, ".perm_test")
        with open(test_file, "w") as f:
            f.write("ok")
        os.remove(test_file)
        return hf_home
    except (OSError, PermissionError) as exc:
        fallback = os.path.expanduser("~/.cache/huggingface")
        logger.warning(
            "Cache directory '%s' is not writable (%s). Falling back to user cache '%s'.",
            hf_home,
            exc,
            fallback,
        )
        try:
            os.makedirs(fallback, exist_ok=True)
            os.environ["HF_HOME"] = fallback
            return fallback
        except Exception as e:
            logger.error("Failed to initialize fallback cache directory: %s", e)
            return None


def _cpu_capability() -> str:
    """读取 CPU 能力字符串；老版本 torch 无该 API 时返回 "unknown"。"""
    try:
        return str(torch.backends.cpu.get_cpu_capability())
    except Exception:  # 探测失败一律按"无 bf16 加速"处理
        return "unknown"


def _read_meminfo_gb() -> float | None:
    try:
        with open("/proc/meminfo", "rb") as fh:
            for line in fh:
                if line.startswith(b"MemTotal:"):
                    return float(line.split()[1]) / (1024 * 1024)
    except Exception:  # 非 Linux 或权限受限
        pass
    return None


def _read_cgroup_limit_gb() -> float | None:
    """读 cgroup 内存上限（GB）。无限制或读不到返回 None。

    **必须查 cgroup**：容器里的 /proc/meminfo 反映主机内存，看不到 compose 的
    `deploy.resources.limits.memory`。只信 meminfo 会在 16GB 主机 + 8G 限额的容器里
    误判为"内存充足"，选出 float32 然后被 OOM kill（实测 exit 137）。
    """
    for path, unlimited in (
        ("/sys/fs/cgroup/memory.max", ("max", "")),
        ("/sys/fs/cgroup/memory/memory.limit_in_bytes", ("",)),
    ):
        try:
            with open(path, "rb") as fh:
                raw = fh.read().strip().decode("ascii", "ignore")
        except Exception:  # cgroup v1/v2 路径差异
            continue
        if raw in unlimited:
            return None
        try:
            value = float(raw)
        except ValueError:
            continue
        # v1 的"无限制"用接近 2^63 的大数表示
        if value <= 0 or value >= 1 << 62:
            return None
        return value / (1024**3)
    return None


def _available_memory_gb() -> float | None:
    """可用内存（GB）= min(cgroup 限额, MemTotal)。都读不到返回 None。"""
    candidates = [v for v in (_read_cgroup_limit_gb(), _read_meminfo_gb()) if v]
    return min(candidates) if candidates else None


def resolve_dtype(device: str) -> torch.dtype:
    """按设备能力选择推理精度；`JEV_DTYPE` 可显式覆盖。

    判定逻辑在 `dtype_policy.choose_dtype_name`（纯函数、无 torch 依赖、可单测），
    这里只负责把名字映射成 torch.dtype 并打日志。
    """
    requested = os.getenv("JEV_DTYPE", "")
    capability = _cpu_capability() if device not in ("cuda", "mps") else ""
    cuda_bf16 = bool(torch.cuda.is_bf16_supported()) if device == "cuda" else False

    normalized = normalize_dtype_name(requested)
    if requested.strip() and requested.strip().lower() != "auto" and normalized is None:
        logger.warning(
            "JEV_DTYPE='%s' is not a recognized dtype (auto/bfloat16/float16/float32), treating as auto",
            requested,
        )

    memory_gb = _available_memory_gb() if device not in ("cuda", "mps") else None
    name = choose_dtype_name(
        device=device,
        requested=requested,
        cuda_bf16_supported=cuda_bf16,
        cpu_capability=capability,
        memory_gb=memory_gb,
    )
    if normalized is not None:
        logger.info("JEV dtype explicitly set by JEV_DTYPE to %s", name)
        if name == "float32" and memory_gb is not None and memory_gb < FP32_MIN_MEMORY_GB:
            logger.warning(
                "JEV_DTYPE=float32 but only %.1fGB memory available (recommended >= %.0fGB): 1.5B model in float32 peaks around 9.2GB and may be OOM killed; raise the container memory limit or use JEV_DTYPE=bfloat16",
                memory_gb,
                FP32_MIN_MEMORY_GB,
            )
    elif device == "cpu":
        _, reason = choose_cpu_dtype_name(
            bf16_native=cpu_supports_bfloat16(capability), memory_gb=memory_gb
        )
        logger.info(
            "cpu capability=%s mem=%.1fGB -> dtype=%s (%s)",
            capability,
            memory_gb if memory_gb is not None else -1,
            name,
            reason,
        )
    elif device == "cuda":
        logger.info("cuda bf16_supported=%s", cuda_bf16)
    return getattr(torch, name)


def get_model_and_tokenizer():
    global _model, _tokenizer
    if _model is not None and _tokenizer is not None:
        return _model, _tokenizer

    _ensure_cache_dir()

    hf_endpoint = os.getenv("HF_ENDPOINT", "").strip()
    if hf_endpoint:
        os.environ["HF_ENDPOINT"] = hf_endpoint

    model_name = os.getenv("JEV_MODEL", "Qwen/Qwen2.5-1.5B-Instruct")
    device = get_device()
    logger.info("Loading JEV base model: %s on %s...", model_name, device)

    _tokenizer = AutoTokenizer.from_pretrained(
        model_name,
        trust_remote_code=True,
    )
    if _tokenizer.pad_token is None:
        _tokenizer.pad_token = _tokenizer.eos_token

    dtype = resolve_dtype(device)
    logger.info("JEV model dtype: %s", dtype)

    _model = AutoModelForCausalLM.from_pretrained(
        model_name,
        torch_dtype=dtype,
        device_map=None,
        trust_remote_code=True,
    )
    if _model.config.pad_token_id is None and _tokenizer.pad_token_id is not None:
        _model.config.pad_token_id = _tokenizer.pad_token_id
    for p in _model.parameters():
        p.requires_grad = False
    _model.to(device)
    _model.eval()
    logger.info("JEV base model loaded successfully.")
    return _model, _tokenizer
