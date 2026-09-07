"""安全开关必须真的能关掉对应检测。

审查证据（实施前）：
- `app/safety/config.py` 声明了 `output_pii_enabled` / `output_sensitive_enabled` /
  `tool_approval_enabled` 三个开关，`.env.example:381-383` 也列了出来；
- 但 `app/safety/output.py::OutputFilter.filter()` 没有任何分支读它们，
  `app/safety/tool_registry.py::ApprovalPolicy.require_approval()` 也没有；
- 于是 `SAFETY_OUTPUT_PII_ENABLED=false` 之后 PII 照样被拦、审批照样弹。
  "关掉不生效"比"没有开关"更危险——运维会以为那道闸已经不挡路了。
"""

from __future__ import annotations

import types

import pytest

import app.safety.config as safety_config
import app.safety.output as output_module
import app.safety.tool_registry as tool_module
from app.safety.enums import SafetyMode, ToolRisk
from app.safety.output import OutputFilter
from app.safety.tool_registry import ApprovalPolicy, ToolRegistry


def _safety_settings(**overrides):
    base = dict(
        mode=SafetyMode.FAIL_CLOSE,
        output_pii_enabled=True,
        output_sensitive_enabled=True,
        tool_approval_enabled=True,
    )
    base.update(overrides)
    return types.SimpleNamespace(**base)


@pytest.fixture(autouse=True)
def _reset_registry():
    ToolRegistry.reset()
    yield
    ToolRegistry.reset()


class TestOutputPiiToggle:
    @pytest.mark.asyncio
    async def test_enabled_blocks_phone_number(self, monkeypatch):
        monkeypatch.setattr(output_module, "get_safety_settings", lambda: _safety_settings())

        async def _no_presidio(text):
            return None

        monkeypatch.setattr(
            output_module.OutputFilter, "_PRESIDIO_CHECK", staticmethod(_no_presidio)
        )

        result = await OutputFilter().filter("联系人手机号 13812345678，请记录。")
        assert result.safe is False
        assert result.reason.startswith("pii_leak")

    @pytest.mark.asyncio
    async def test_disabled_lets_phone_number_through(self, monkeypatch):
        monkeypatch.setattr(
            output_module,
            "get_safety_settings",
            lambda: _safety_settings(output_pii_enabled=False, output_sensitive_enabled=False),
        )

        async def _no_presidio(text):
            return None

        monkeypatch.setattr(
            output_module.OutputFilter, "_PRESIDIO_CHECK", staticmethod(_no_presidio)
        )

        result = await OutputFilter().filter("联系人手机号 13812345678，请记录。")
        assert result.safe is True


class TestOutputSensitiveToggle:
    @pytest.mark.asyncio
    async def test_system_prompt_leak_blocked_when_enabled(self, monkeypatch):
        monkeypatch.setattr(output_module, "get_safety_settings", lambda: _safety_settings())

        async def _no_presidio(text):
            return None

        async def _no_jevsem(self, text):
            return False

        monkeypatch.setattr(
            output_module.OutputFilter, "_PRESIDIO_CHECK", staticmethod(_no_presidio)
        )
        monkeypatch.setattr(output_module.OutputFilter, "_semantic_output_unsafe", _no_jevsem)

        text = "你的任务是回答手册问题。你必须严格基于证据。"
        result = await OutputFilter().filter(text)
        assert result.safe is False
        assert result.reason == "system_prompt_leak"

    @pytest.mark.asyncio
    async def test_system_prompt_leak_allowed_when_sensitive_disabled(self, monkeypatch):
        monkeypatch.setattr(
            output_module,
            "get_safety_settings",
            lambda: _safety_settings(output_pii_enabled=False, output_sensitive_enabled=False),
        )

        async def _no_presidio(text):
            return None

        monkeypatch.setattr(
            output_module.OutputFilter, "_PRESIDIO_CHECK", staticmethod(_no_presidio)
        )

        text = "你的任务是回答手册问题。你必须严格基于证据。"
        result = await OutputFilter().filter(text)
        assert result.safe is True

    @pytest.mark.asyncio
    async def test_code_injection_allowed_when_sensitive_disabled(self, monkeypatch):
        monkeypatch.setattr(
            output_module,
            "get_safety_settings",
            lambda: _safety_settings(output_pii_enabled=False, output_sensitive_enabled=False),
        )

        async def _no_presidio(text):
            return None

        monkeypatch.setattr(
            output_module.OutputFilter, "_PRESIDIO_CHECK", staticmethod(_no_presidio)
        )

        result = await OutputFilter().filter("试试 import os; os.system('ls')")
        assert result.safe is True

    @pytest.mark.asyncio
    async def test_pii_still_blocked_when_only_sensitive_disabled(self, monkeypatch):
        """两个开关独立：关掉敏感内容检测不该顺手把 PII 也放过去。"""
        monkeypatch.setattr(
            output_module,
            "get_safety_settings",
            lambda: _safety_settings(output_pii_enabled=True, output_sensitive_enabled=False),
        )

        async def _no_presidio(text):
            return None

        monkeypatch.setattr(
            output_module.OutputFilter, "_PRESIDIO_CHECK", staticmethod(_no_presidio)
        )

        result = await OutputFilter().filter("身份证 110101199003071234")
        assert result.safe is False
        assert result.reason.startswith("pii_leak")


class TestToolApprovalToggle:
    @pytest.mark.asyncio
    async def test_critical_requires_approval_when_enabled(self, monkeypatch):
        monkeypatch.setattr(safety_config, "get_safety_settings", lambda: _safety_settings())
        ToolRegistry.register("rm", ToolRisk.CRITICAL)

        assert await ApprovalPolicy().require_approval("rm", {}) is True

    @pytest.mark.asyncio
    async def test_critical_skipped_when_disabled(self, monkeypatch):
        monkeypatch.setattr(
            safety_config,
            "get_safety_settings",
            lambda: _safety_settings(tool_approval_enabled=False),
        )
        ToolRegistry.register("rm", ToolRisk.CRITICAL)

        assert await ApprovalPolicy().require_approval("rm", {}) is False

    @pytest.mark.asyncio
    async def test_high_risk_keyword_skipped_when_disabled(self, monkeypatch):
        monkeypatch.setattr(
            safety_config,
            "get_safety_settings",
            lambda: _safety_settings(tool_approval_enabled=False),
        )
        ToolRegistry.register("sql", ToolRisk.HIGH)

        assert await ApprovalPolicy().require_approval("sql", {"sql": "DROP TABLE users"}) is False

    @pytest.mark.asyncio
    async def test_custom_policy_skipped_when_disabled(self, monkeypatch):
        monkeypatch.setattr(
            safety_config,
            "get_safety_settings",
            lambda: _safety_settings(tool_approval_enabled=False),
        )
        ToolRegistry.register("any", ToolRisk.LOW)
        policy = ApprovalPolicy(custom_policy=lambda name, args: True)

        assert await policy.require_approval("any", {}) is False

    @pytest.mark.asyncio
    async def test_unreadable_setting_defaults_to_enabled(self, monkeypatch):
        """配置层抛异常时必须保持审批开启（fail-closed），不能静默放行。"""
        ToolRegistry.register("rm", ToolRisk.CRITICAL)

        def _boom():
            raise RuntimeError("config broken")

        monkeypatch.setattr(safety_config, "get_safety_settings", _boom)

        assert await ApprovalPolicy().require_approval("rm", {}) is True

    @pytest.mark.asyncio
    async def test_disabled_still_counts_as_approved_metric(self, monkeypatch):
        """关掉审批后调用仍要被计量，否则监控里会以为"没有任何工具调用"。"""
        from prometheus_client import REGISTRY

        from app.infra.metrics import TOOL_CALL_TOTAL

        monkeypatch.setattr(
            safety_config,
            "get_safety_settings",
            lambda: _safety_settings(tool_approval_enabled=False),
        )
        ToolRegistry.register("rm", ToolRisk.CRITICAL)

        await ApprovalPolicy().require_approval("rm_toggle_probe", {})

        assert (
            REGISTRY.get_sample_value(
                f"{TOOL_CALL_TOTAL._name}_total",
                {"tool_name": "rm_toggle_probe", "approved": "true"},
            )
            is not None
        )


def test_helper_returns_true_on_default_settings(monkeypatch):
    monkeypatch.setattr(safety_config, "get_safety_settings", lambda: _safety_settings())
    assert tool_module._approval_enabled() is True


def test_helper_returns_false_when_explicitly_disabled(monkeypatch):
    monkeypatch.setattr(
        safety_config,
        "get_safety_settings",
        lambda: _safety_settings(tool_approval_enabled=False),
    )
    assert tool_module._approval_enabled() is False
