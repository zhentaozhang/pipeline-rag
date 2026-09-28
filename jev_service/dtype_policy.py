"""JEV 推理精度的选择策略（不依赖 torch，便于在任何环境下单测）。

为什么单独成文件：`model_loader` 顶层 `import torch`，而主仓的测试环境（`uv sync
--extra dev`）并不安装 torch——jev_service 的依赖只在它自己的镜像里。若把策略逻辑
留在 model_loader 里，相关单测只能 `importorskip`，在 CI 上永远是 skip，等于没有防护。

2026-11 的 CI 回归正是这一类：CPU 上没有 AVX512-BF16 时 PyTorch 只能软件模拟
bf16，前向耗时从 ~0.95s/样本劣化到 >25s 并打穿客户端超时，最终以"门禁指标全 0"
的形式暴露。该回归的直接诱因不是这段策略本身，而是 CI 里显式钉了
`JEV_DTYPE=bfloat16`，把这里的自动决策彻底绕过——所以"在 CI 里显式指定精度"
必须同时改这里，否则测的不是生产会走的路径。

2026-11-24 在真实 runner 上做的三档基准（同一台机器、同一镜像）：
  bfloat16  1q=25810ms  5q=160359ms
  float32   1q= 4809ms  5q= 25114ms   ← 快 5.4 倍，峰值内存 6.92GiB，无 OOM
  auto      1q=25763ms  5q=159200ms   ← 当时因阈值 10.0GB > 可用 7.7GB 误选 bf16
修正阈值后 auto 与显式 fp32 走同一分支，两者不再分叉。
"""

from __future__ import annotations

# JEV_DTYPE 允许的取值归一化表（含常见简写）。值为 torch dtype 的属性名。
DTYPE_ALIASES: dict[str, str] = {
    "bf16": "bfloat16",
    "bfloat16": "bfloat16",
    "fp16": "float16",
    "float16": "float16",
    "half": "float16",
    "fp32": "float32",
    "float32": "float32",
    "float": "float32",
}

# torch.backends.cpu.get_cpu_capability() 返回值中，代表"bf16 有硬件加速"的那些。
# 覆盖 x86（AVX512-BF16 / AMX）与 ARM（原生 BF16 扩展）两种命名风格。
BF16_CAPABILITIES: frozenset[str] = frozenset(
    {
        "avx512bf16",
        "avx512_bf16",
        "amx-bf16",
        "amx-float16",
        "bf16",
    }
)


def normalize_dtype_name(requested: str | None) -> str | None:
    """把 `JEV_DTYPE` 的原始值归一成 torch dtype 名；无法识别返回 None（=走 auto）。

    空字符串与 "auto" 都表示走自动策略。
    """
    value = (requested or "").strip().lower()
    if not value or value == "auto":
        return None
    return DTYPE_ALIASES.get(value)


def cpu_supports_bfloat16(capability: str | None) -> bool:
    """给定 CPU 能力字符串，判断 bf16 是否有硬件加速。未知能力一律视为不支持。"""
    return (capability or "").strip().lower() in BF16_CAPABILITIES


def choose_dtype_name(
    *,
    device: str,
    requested: str | None,
    cuda_bf16_supported: bool = False,
    cpu_capability: str | None = None,
    memory_gb: float | None = None,
) -> str:
    """纯函数：决定推理精度名（bfloat16 / float16 / float32）。

    优先级：JEV_DTYPE 显式值 > 设备能力与内存预算。
      - cuda：有 bf16 硬件支持则 bfloat16，否则 float16
      - mps：float16
      - cpu：见 `choose_cpu_dtype_name`（原生 bf16 支持 × 可用内存）
    """
    explicit = normalize_dtype_name(requested)
    if explicit:
        return explicit
    if device == "cuda":
        return "bfloat16" if cuda_bf16_supported else "float16"
    if device == "mps":
        return "float16"
    name, _ = choose_cpu_dtype_name(
        bf16_native=cpu_supports_bfloat16(cpu_capability), memory_gb=memory_gb
    )
    return name


# float32 的 1.5B 模型实测峰值内存。2026-11-24 在 GitHub ubuntu-latest runner 上测得
# cgroup memory.peak = 7_425_806_336 字节 = 6.92GiB，涵盖模型加载 + 预热 + 5 问题前向
# （加载后与压测后两次读数一致，说明峰值确实来自推理而非加载瞬时）。
# 早先按"权重 6.2GB + 加载期原始权重 3GB ≈ 9.2GB"估算，实测高估 33%，把阈值定成 10.0，
# 结果 7.7GiB 的 runner 上永远选 bf16 软件模拟（25.8s vs fp32 3.6s，差 7 倍）。
FP32_PEAK_MEMORY_GB = 6.92

# 峰值之上留 5% 余量再作为阈值：实测值是单次采样，不同 tokenizer 长度的激活值会浮动。
# 5% 让 8GiB runner（可用 7.7GiB）能选 fp32（余量 0.45GiB），又不会在真的快满了时硬上。
FP32_HEADROOM_RATIO = 1.05

FP32_MIN_MEMORY_GB = round(FP32_PEAK_MEMORY_GB * FP32_HEADROOM_RATIO, 2)


def choose_cpu_dtype_name(
    *,
    bf16_native: bool,
    memory_gb: float | None,
) -> tuple[str, str]:
    """CPU 上的精度决策，返回 (dtype 名, 原因)。

    两个约束共同决定：
      - **速度**：CPU 无原生 bf16 指令集时，bf16 前向需软件模拟，明显更慢
        （2026-11-24 runner 实测：bf16 25.8s / fp32 3.6s，单问题差 7 倍）。
      - **内存**：float32 的加载峰值实测 6.92GiB，内存不足会直接 OOM kill。

    因此"无原生 bf16 但有足够内存"才选 float32；内存不足时退回 bfloat16，
    接受速度损失以保证能起来（而不是起不来）。
    """
    if bf16_native:
        return "bfloat16", "CPU 原生支持 bf16，用 bfloat16（内存与速度最优）"
    if memory_gb is None:
        return "float32", "CPU 无原生 bf16 且内存未知，优先 float32（避免软件模拟）"
    if memory_gb < FP32_MIN_MEMORY_GB:
        return (
            "bfloat16",
            f"CPU 无原生 bf16，但可用内存 {memory_gb:.1f}GB < {FP32_MIN_MEMORY_GB:.1f}GB 阈值，"
            "float32 有 OOM 风险；退回 bfloat16（速度约慢 7 倍，可用 JEV_DTYPE 覆盖）",
        )
    return (
        "float32",
        f"CPU 无原生 bf16，可用内存 {memory_gb:.1f}GB >= {FP32_MIN_MEMORY_GB:.1f}GB 阈值，"
        "用 float32 避免 bf16 软件模拟（实测快约 7 倍）",
    )
