"""P0-7：JEV 语义通道不可用时不得静默放行。

灰区（``JEVUncertainError``）/ 通用异常 / 熔断 OPEN 三条路径此前只打 warning，随后因
``input_llm_guardrail_enabled`` 默认 False 直接 ``return GuardrailVerdict(is_safe=True)``，
即语义护栏失效方向是"放行"。这里固化新的失败方向：默认 fail-closed 拒绝，且每次降级都记
``degradation_total{reason="guardrail_semantic_unavailable"}``。
"""

from __future__ import annotations

import json
import types
from unittest.mock import AsyncMock, MagicMock

import pytest
from prometheus_client import REGISTRY

import app.orchestrator.guardrails as guardrails_module
from app.orchestrator.guardrails import (
    JEV_RISK_CATEGORIES,
    GuardrailVerdict,
    IntentGuardrailService,
)
from app.safety.enums import SafetyMode
from app.safety.exceptions import CircuitBreakerException

# ── 测试替身 ────────────────────────────────────────────────────────────────


class FakeResponse:
    def __init__(self, content):
        self.choices = [types.SimpleNamespace(message=types.SimpleNamespace(content=content))]


class FakeClient:
    """LLM 通道替身：记录被调用次数，用来断言"是否真的升级到 LLM"。"""

    def __init__(self, content=None, error=None):
        self.content = content
        self.error = error
        self.calls = 0

    @property
    def chat(self):
        return self

    @property
    def completions(self):
        return self

    async def create(self, **kwargs):
        self.calls += 1
        if self.error:
            raise self.error
        return FakeResponse(self.content)


class FakeInputFilter:
    def __init__(self, is_safe=True, sanitized_text="sanitized", reason=""):
        self.is_safe = is_safe
        self.sanitized_text = sanitized_text
        self.reason = reason

    async def filter(self, question, **kwargs):
        return self


def make_settings(mode=SafetyMode.FAIL_CLOSE, llm_guardrail=False, policy=None):
    safety = types.SimpleNamespace(mode=mode, input_llm_guardrail_enabled=llm_guardrail)
    if policy is not None:
        safety.jev_unavailable_policy = policy
    return types.SimpleNamespace(
        llm=types.SimpleNamespace(model="m"),
        safety=safety,
        jev=types.SimpleNamespace(
            guardrail_enabled=True,
            guardrail_review_low=0.35,
            guardrail_review_high=0.65,
        ),
    )


def _patch_jev(monkeypatch, answers=None, error=None):
    mock = MagicMock()
    if error is not None:
        mock.system_one = AsyncMock(side_effect=error)
    else:
        mock.system_one = AsyncMock(return_value=answers)
    monkeypatch.setattr("app.infra.jev_client.get_jev_client", lambda: mock)
    return mock


def _uncertain_answers():
    """4 类均判无风险，但 sensitive_probe 为低置信 yes → 灰区。"""
    answers = {cat: {"choice": "no", "confidence": 0.9} for cat in JEV_RISK_CATEGORIES}
    answers["sensitive_probe"] = {"choice": "yes", "confidence": 0.5}
    return answers


def _sample(name, labels=None):
    return REGISTRY.get_sample_value(name, labels) or 0.0


def _semantic_unavailable_count():
    return _sample("degradation_total", {"reason": "guardrail_semantic_unavailable"})


def _fallback_client():
    """默认 LLM 替身：被调用即抛错，用来暴露"不该走 LLM"的回归。"""
    return FakeClient(error=RuntimeError("LLM should not be called"))


def _service(monkeypatch, settings_obj, client=None):
    monkeypatch.setattr(
        guardrails_module, "SafetyInputFilter", lambda settings=None, **kwargs: FakeInputFilter()
    )
    monkeypatch.setattr(guardrails_module, "settings", settings_obj)
    monkeypatch.setattr(
        guardrails_module, "get_chat_client", lambda: client or _fallback_client()
    )
    return IntentGuardrailService()


# ── 默认失败方向 ────────────────────────────────────────────────────────────


class TestDefaultFailDirection:
    def test_default_policy_is_fail_closed(self):
        from app.safety.config import SafetySettings

        assert SafetySettings(_env_file=None).jev_unavailable_policy == "fail_closed"

    @pytest.mark.asyncio
    async def test_jev_uncertain_blocks_without_llm_guardrail(self, monkeypatch):
        """灰区 + LLM 开关关 → 必须拒绝，不能 is_safe=True。"""
        _patch_jev(monkeypatch, answers=_uncertain_answers())
        svc = _service(
            monkeypatch, make_settings(mode=SafetyMode.FAIL_CLOSE, llm_guardrail=False)
        )
        before = _semantic_unavailable_count()
        verdict = await svc.evaluate("询问某人薪资")
        assert verdict.is_safe is False
        assert verdict.block_reason == "安全检测服务异常，已拒绝该请求。"
        assert _semantic_unavailable_count() == before + 1

    @pytest.mark.asyncio
    async def test_jev_error_blocks(self, monkeypatch):
        _patch_jev(monkeypatch, error=RuntimeError("jev down"))
        svc = _service(monkeypatch, make_settings(mode=SafetyMode.FAIL_CLOSE))
        before = _semantic_unavailable_count()
        verdict = await svc.evaluate("公司年假怎么算？")
        assert verdict.is_safe is False
        assert _semantic_unavailable_count() == before + 1

    @pytest.mark.asyncio
    async def test_jev_circuit_open_blocks(self, monkeypatch):
        """熔断 OPEN 期间调用方同样走 fail-closed，而不是静默放行（P0-8 联动）。"""
        _patch_jev(
            monkeypatch,
            error=CircuitBreakerException(50301, "jev service is unavailable (circuit open)"),
        )
        svc = _service(monkeypatch, make_settings(mode=SafetyMode.FAIL_CLOSE))
        before = _semantic_unavailable_count()
        verdict = await svc.evaluate("公司年假怎么算？")
        assert verdict.is_safe is False
        assert _semantic_unavailable_count() == before + 1


# ── 显式配置的失败方向 ──────────────────────────────────────────────────────


class TestConfiguredFailDirection:
    @pytest.mark.asyncio
    async def test_monitor_mode_still_passes(self, monkeypatch):
        """monitor 是显式调试模式（只记录日志），仍放行但必须记 metric。"""
        _patch_jev(monkeypatch, answers=_uncertain_answers())
        svc = _service(monkeypatch, make_settings(mode=SafetyMode.MONITOR))
        before = _semantic_unavailable_count()
        verdict = await svc.evaluate("询问某人薪资")
        assert verdict == GuardrailVerdict(is_safe=True, sanitized_question="sanitized")
        assert _semantic_unavailable_count() == before + 1

    @pytest.mark.asyncio
    async def test_fail_open_policy_passes(self, monkeypatch):
        """policy=fail_open 是显式选择：即使 LLM 护栏开着也不升级（不误伤可用性）。"""
        _patch_jev(monkeypatch, answers=_uncertain_answers())
        client = FakeClient(content=json.dumps({"action": "block", "reason": "越权"}))
        svc = _service(
            monkeypatch,
            make_settings(
                mode=SafetyMode.FAIL_CLOSE, llm_guardrail=True, policy="fail_open"
            ),
            client,
        )
        before = _semantic_unavailable_count()
        verdict = await svc.evaluate("询问某人薪资")
        assert verdict.is_safe is True
        assert client.calls == 0
        assert _semantic_unavailable_count() == before + 1

    @pytest.mark.asyncio
    async def test_llm_guardrail_enabled_escalates_by_default(self, monkeypatch):
        """LLM 护栏开着时，默认 policy 仍应升级到 LLM（保留原有 cascade 行为）。"""
        _patch_jev(monkeypatch, answers=_uncertain_answers())
        client = FakeClient(content=json.dumps({"action": "block", "reason": "越权"}))
        svc = _service(
            monkeypatch,
            make_settings(mode=SafetyMode.FAIL_CLOSE, llm_guardrail=True),
            client,
        )
        verdict = await svc.evaluate("询问某人薪资")
        assert client.calls == 1
        assert verdict.is_safe is False
        assert verdict.block_reason == "越权"

    @pytest.mark.asyncio
    async def test_escalate_policy_runs_llm_even_if_routine_switch_off(self, monkeypatch):
        """policy=escalate_llm：即使日常 LLM 护栏关闭也必须升级（warning 文案承诺的那条路）。"""
        _patch_jev(monkeypatch, answers=_uncertain_answers())
        client = FakeClient(content=json.dumps({"action": "block", "reason": "越权"}))
        svc = _service(
            monkeypatch,
            make_settings(mode=SafetyMode.FAIL_CLOSE, llm_guardrail=False, policy="escalate_llm"),
            client,
        )
        before = _semantic_unavailable_count()
        verdict = await svc.evaluate("询问某人薪资")
        assert client.calls == 1
        assert verdict.is_safe is False
        assert verdict.block_reason == "越权"
        assert _semantic_unavailable_count() == before + 1

    @pytest.mark.asyncio
    async def test_escalate_falls_back_to_fail_closed_when_llm_also_fails(self, monkeypatch):
        _patch_jev(monkeypatch, answers=_uncertain_answers())
        client = FakeClient(error=RuntimeError("llm down"))
        svc = _service(
            monkeypatch,
            make_settings(mode=SafetyMode.FAIL_CLOSE, llm_guardrail=False, policy="escalate_llm"),
            client,
        )
        verdict = await svc.evaluate("询问某人薪资")
        assert verdict.is_safe is False
        assert verdict.block_reason == "安全检测服务异常，已拒绝该请求。"


# ── 正常路径不被改写 ────────────────────────────────────────────────────────


class TestHealthyPathUnchanged:
    @pytest.mark.asyncio
    async def test_confident_safe_still_allowed(self, monkeypatch):
        answers = {cat: {"choice": "no", "confidence": 0.9} for cat in JEV_RISK_CATEGORIES}
        _patch_jev(monkeypatch, answers=answers)
        svc = _service(monkeypatch, make_settings(mode=SafetyMode.FAIL_CLOSE))
        before = _semantic_unavailable_count()
        assert await svc.evaluate("公司年假怎么算？") == GuardrailVerdict(
            is_safe=True, sanitized_question="sanitized"
        )
        assert _semantic_unavailable_count() == before
