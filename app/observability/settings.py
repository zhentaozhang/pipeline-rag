"""可观测性开关与采样配置。"""

from __future__ import annotations

from pydantic_settings import BaseSettings


class ObservabilitySettings(BaseSettings):
    sample_rate: float = 1.0
    span_store_batch_size: int = 50
    retention_days: int = 30
