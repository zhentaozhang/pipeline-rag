"""JEV 超时默认值必须能容纳一次多问题判定的真实耗时。

回归背景（2026-11 GitHub CI 持续红）：guardrail 单个样本要问 5 个问题
（4 类风险 + injection），健康态 x86 CPU 上实测 4.7s，算力抖动时可达 35s。
默认 30.0s 恰好卡在劣化态以内 —— 每个样本都被记成 ReadTimeout，
连续 5 次后熔断器打开，后续全部 `circuit open`，最终报告里 recall/precision/F1
全是 0.000，看起来像模型质量崩了，实际是超时配置太紧。

注意：这里读 `model_fields[...].default` 而不是 `JEVSettings()`，
否则本地 `.env` 的覆盖值会让断言失去意义（开发者本机就是 10.0）。
"""

from __future__ import annotations

from pathlib import Path

from app.config.jev import JEVSettings

_REPO_ROOT = Path(__file__).resolve().parents[4]
_ENV_EXAMPLE = _REPO_ROOT / ".env.example"

# 健康态单次多问题判定 ~4.7s。30s 是 6 倍余量，实测仍不够。
_MIN_SAFE_TIMEOUT_SECONDS = 30.0
# float32 下 1.5B 模型加载峰值约 9.2GB（6.2GB fp32 权重 + 3GB 原始 bf16）
_FP32_MIN_MEMORY_GB = 10.0


def _field_default(name: str):
    return JEVSettings.model_fields[name].default


def _env_example_value(key: str) -> str | None:
    for raw in _ENV_EXAMPLE.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line.startswith(f"{key}="):
            return line.partition("=")[2].split("#", 1)[0].strip()
    return None


class TestJevTimeoutDefault:
    def test_default_leaves_room_for_multi_question_judgement(self):
        default = _field_default("timeout_seconds")
        assert default > _MIN_SAFE_TIMEOUT_SECONDS, (
            f"JEV 默认超时 {default}s 太紧：多问题判定在算力抖动时会超过它，"
            "导致 ReadTimeout → 熔断 → 指标全 0"
        )

    def test_default_is_not_unbounded(self):
        # 上界同样重要：单次依赖调用不能无限等，否则请求会一直挂住
        assert _field_default("timeout_seconds") <= 300.0

    def test_env_example_matches_code_default(self):
        raw = _env_example_value("JEV_TIMEOUT_SECONDS")
        assert raw is not None, ".env.example 缺少 JEV_TIMEOUT_SECONDS"
        assert float(raw) == _field_default("timeout_seconds"), (
            f".env.example 的 JEV_TIMEOUT_SECONDS={raw} 与代码默认 "
            f"{_field_default('timeout_seconds')} 不一致："
            "模板漂移会让照抄模板的部署跑出两套行为"
        )


class TestEnvExampleJevDtype:
    def test_dtype_setting_exposed(self):
        assert _env_example_value("JEV_DTYPE") is not None, (
            ".env.example 缺 JEV_DTYPE：CPU 无 AVX512-BF16 时 bf16 需软件模拟，"
            "运维必须能显式关掉 auto 探测"
        )

    def test_dtype_is_auto_by_default(self):
        assert _env_example_value("JEV_DTYPE") == "auto", (
            "默认应交给 auto 决策：不同机器 CPU 能力与内存预算不同，写死任何一种精度"
            "都会在另一类机器上出问题（float32 在 8G 容器会被 OOM kill）"
        )

    def test_memory_limit_consistent_with_dtype(self):
        """内存上限必须与*.env.example 里指定的精度*自洽。

        显式 float32 → 需要 >= 10GB；auto（默认在 8G 容器里落 bf16，权重约 3.5GB）
        → 8GB 足够。两者不一致时容器会在预热阶段被 OOM kill（实测 exit 137）。
        """
        dtype = (_env_example_value("JEV_DTYPE") or "").lower()
        raw = _env_example_value("JEV_MEMORY_LIMIT")
        assert raw is not None, ".env.example 缺少 JEV_MEMORY_LIMIT"
        assert raw.upper().endswith("G")
        limit = float(raw[:-1])
        if dtype == "float32":
            assert limit >= _FP32_MIN_MEMORY_GB, (
                f"JEV_DTYPE=float32 但 JEV_MEMORY_LIMIT={raw}："
                f"加载峰值约 9.2GB，需要 >= {_FP32_MIN_MEMORY_GB}G"
            )
        else:
            # bf16/fp16/auto：权重约 3.5GB，加激活值峰值约 5GB
            assert limit >= 6.0, (
                f"JEV_MEMORY_LIMIT={raw} 对 {dtype or 'auto'} 过小："
                "模型权重加推理激活值需要 6GB 以上"
            )
