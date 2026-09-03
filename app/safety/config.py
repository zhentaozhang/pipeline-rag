"""
安全检测层配置
"""

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict

from app.safety.enums import SafetyMode

_ENV_FILE = str(Path(__file__).resolve().parent.parent.parent / ".env")


class SafetySettings(BaseSettings):
    """安全检测层全局配置"""

    mode: SafetyMode = SafetyMode.FAIL_CLOSE

    # L1 输入检测
    input_pii_enabled: bool = True
    input_injection_enabled: bool = True
    input_injection_threshold: float = 7.0
    # P0-1a: LLM 深度意图护栏（规则通道已含注入检测/PII，LLM 通道仅作兜底，默认关闭以减 LLM 调用）
    input_llm_guardrail_enabled: bool = False
    # JEV System 1 决策护栏（单 pass 毫秒级判别，支持常态化深度安全审计）
    jev_guardrail_enabled: bool = True
    jev_safe_threshold: float = 0.50
    # P0-7: JEV 语义通道不可用（灰区 uncertain / 异常 / 熔断 OPEN）时的失败方向。
    # 历史行为是"两条 except 只打 warning，随后因 LLM 护栏默认关闭而放行"——语义护栏
    # 失效方向是放行，属最危险的静默降级。现按配置显式选择：
    #   fail_closed   —— 拒绝请求（默认，安全模式）
    #   escalate_llm  —— 升级到 LLM 深度护栏（即使 input_llm_guardrail_enabled 关闭）
    #   fail_open     —— 显式放行（仅调试，必须留 metric）
    jev_unavailable_policy: Literal["fail_closed", "escalate_llm", "fail_open"] = "fail_closed"

    # L3 输出检测
    output_pii_enabled: bool = True
    output_sensitive_enabled: bool = True

    # L2 工具准入
    tool_approval_enabled: bool = True

    model_config = SettingsConfigDict(env_prefix="SAFETY_", env_file=_ENV_FILE, extra="ignore")


@lru_cache
def get_safety_settings() -> SafetySettings:
    return SafetySettings()


class CircuitBreakerSettings(BaseSettings):
    """熔断器全局配置"""

    enabled: bool = True
    llm_failure_threshold: int = 5
    llm_recovery_timeout: int = 60
    default_timeout: int = 30

    model_config = SettingsConfigDict(env_prefix="CB_", env_file=_ENV_FILE, extra="ignore")
