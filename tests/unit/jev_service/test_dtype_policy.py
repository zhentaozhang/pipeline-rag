"""JEV 推理精度选择策略（纯函数，无需 torch 即可测试）。

背景（CI 回归 2026-11）：`model_loader` 曾把 CPU 分支的 dtype 写死为 `torch.bfloat16`。
GitHub ubuntu-latest 的 CPU 没有 AVX512-BF16，PyTorch 只能软件模拟 bf16，同一 commit、
同一镜像下 guardrail 样本从 4.7s 劣化到 >30s，打穿客户端超时并触发熔断，最终让
decision-ab 门禁以"模型指标全 0"的形式报错——看起来像模型退化，实际是算力配置问题。

这些用例锁住"按设备能力选精度"，防止再退回写死 bf16。
"""

from __future__ import annotations

import pytest

from jev_service.dtype_policy import (
    FP32_MIN_MEMORY_GB,
    choose_cpu_dtype_name,
    choose_dtype_name,
    cpu_supports_bfloat16,
    normalize_dtype_name,
)


class TestNormalizeDtypeName:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("bf16", "bfloat16"),
            ("bfloat16", "bfloat16"),
            ("fp16", "float16"),
            ("float16", "float16"),
            ("half", "float16"),
            ("fp32", "float32"),
            ("float32", "float32"),
            ("float", "float32"),
        ],
    )
    def test_aliases(self, raw, expected):
        assert normalize_dtype_name(raw) == expected

    @pytest.mark.parametrize("raw", ["", None, "   ", "auto", "AUTO"])
    def test_auto_variants_mean_no_override(self, raw):
        assert normalize_dtype_name(raw) is None

    def test_unknown_value_means_no_override(self):
        assert normalize_dtype_name("int8") is None

    def test_case_and_whitespace_insensitive(self):
        assert normalize_dtype_name("  FP32  ") == "float32"


class TestCpuSupportsBfloat16:
    @pytest.mark.parametrize("cap", ["avx512bf16", "AVX512BF16", "amx-bf16", "amx-float16", "bf16"])
    def test_native_bf16_capabilities(self, cap):
        assert cpu_supports_bfloat16(cap) is True

    @pytest.mark.parametrize("cap", ["default", "avx2", "unknown", "", None])
    def test_everything_else_is_unsupported(self, cap):
        assert cpu_supports_bfloat16(cap) is False


class TestChooseDtypeName:
    """核心断言：CPU 无原生 bf16 时必须回落 float32。"""

    def test_cpu_without_bf16_uses_float32(self):
        assert (
            choose_dtype_name(device="cpu", requested=None, cpu_capability="default") == "float32"
        )

    def test_cpu_with_bf16_uses_bfloat16(self):
        assert (
            choose_dtype_name(device="cpu", requested="", cpu_capability="avx512bf16") == "bfloat16"
        )

    def test_cuda_prefers_bfloat16_when_supported(self):
        assert choose_dtype_name(device="cuda", requested=None, cuda_bf16_supported=True) == (
            "bfloat16"
        )

    def test_cuda_falls_back_to_float16(self):
        assert choose_dtype_name(device="cuda", requested=None, cuda_bf16_supported=False) == (
            "float16"
        )

    def test_mps_uses_float16(self):
        assert choose_dtype_name(device="mps", requested=None) == "float16"

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [("fp32", "float32"), ("bf16", "bfloat16"), ("half", "float16")],
    )
    def test_explicit_override_wins_over_device_capability(self, raw, expected):
        # 显式指定优先：即便 CPU 无 bf16 能力，用户要求 bf16 也照办（自担性能）
        assert (
            choose_dtype_name(
                device="cpu",
                requested=raw,
                cuda_bf16_supported=True,
                cpu_capability="default",
            )
            == expected
        )

    def test_auto_keyword_does_not_override(self):
        assert (
            choose_dtype_name(device="cpu", requested="auto", cpu_capability="default") == "float32"
        )


class TestChooseCpuDtypeName:
    """CPU 决策是速度与内存的双约束。

    标定依据（2026-11-24 真实 runner 实测，bf16 25.8s / fp32 3.6s，单问题差 7 倍）：
    fp32 峰值内存 6.92GiB、容器可用 7.75GiB 时无 OOM，故阈值取 7.5GB。
    """

    def test_native_bf16_wins_regardless_of_memory(self):
        name, reason = choose_cpu_dtype_name(bf16_native=True, memory_gb=4.0)
        assert name == "bfloat16"
        assert "原生" in reason

    def test_no_bf16_with_ample_memory_uses_float32(self):
        name, reason = choose_cpu_dtype_name(bf16_native=False, memory_gb=16.0)
        assert name == "float32"
        assert "软件模拟" in reason

    def test_runner_sized_memory_picks_float32(self):
        """GitHub ubuntu-latest 实测可用 7.7GB：必须选 float32。

        回归护栏：阈值曾定为 10.0，比实测峰值 6.92GiB 高 33%，导致 runner 上
        永远选 bfloat16 软件模拟，单问题 25.8s（fp32 只需 3.6s），门禁撞超时。
        """
        name, reason = choose_cpu_dtype_name(bf16_native=False, memory_gb=7.7)
        assert name == "float32"
        assert "软件模拟" in reason

    def test_no_bf16_with_tight_memory_falls_back_to_bfloat16(self):
        # 4G 容器里 fp32（峰值 6.92GiB）必被 OOM kill，必须退回 bf16
        name, reason = choose_cpu_dtype_name(bf16_native=False, memory_gb=4.0)
        assert name == "bfloat16"
        assert "OOM" in reason

    def test_memory_threshold_boundary(self):
        below, _ = choose_cpu_dtype_name(bf16_native=False, memory_gb=FP32_MIN_MEMORY_GB - 0.1)
        at, _ = choose_cpu_dtype_name(bf16_native=False, memory_gb=FP32_MIN_MEMORY_GB)
        assert below == "bfloat16"
        assert at == "float32"

    def test_unknown_memory_prefers_float32(self):
        name, _ = choose_cpu_dtype_name(bf16_native=False, memory_gb=None)
        assert name == "float32"


class TestMemoryAwareChooseDtype:
    def test_memory_gate_applies_to_auto(self):
        assert (
            choose_dtype_name(device="cpu", requested=None, cpu_capability="default", memory_gb=6.0)
            == "bfloat16"
        )
        assert (
            choose_dtype_name(
                device="cpu", requested=None, cpu_capability="default", memory_gb=16.0
            )
            == "float32"
        )

    def test_explicit_override_ignores_memory_gate(self):
        assert (
            choose_dtype_name(
                device="cpu", requested="fp32", cpu_capability="default", memory_gb=4.0
            )
            == "float32"
        )

    def test_gpu_branches_unaffected_by_memory(self):
        assert (
            choose_dtype_name(device="cuda", requested=None, cuda_bf16_supported=True) == "bfloat16"
        )
        assert choose_dtype_name(device="mps", requested=None) == "float16"
