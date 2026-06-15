"""企业业务 Skill 的 Mock 数据闸门。

背景：``app/mcp/skills/enterprise_business.py`` 内置了一份演示用员工档案
（姓名、工号、身份证掩码、报销单号与金额）。任何已登录用户问"我还有几天年假"
拿到的都是这份**虚构数据**，这在生产环境属于"系统给出看似权威的错误业务事实"。

本组测试锁定三条契约：
1. ``APP_ENV=production`` 时三个工具一律返回"数据源未接入"，且不得泄露 mock PII；
2. 非生产环境保持既有演示行为（否则演示/联调链路直接坏掉）；
3. 工号/姓名匹配不得把 mock 身份当成"本人"，否则 ``张明`` 这个字符串就是一条免鉴权后门。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

import app.config as app_config
from app.common.tenant import Identity, set_current_identity
from app.mcp.skills.enterprise_business import (
    get_employee_profile,
    query_leave_balance,
    query_reimbursement_status,
)

_MOCK_PII_MARKERS = ("张明", "XEH202510018", "120103********1518", "BX20260218001")


def _patch_settings(monkeypatch: pytest.MonkeyPatch, *, env: str, enabled: bool = True) -> None:
    fake = SimpleNamespace(app=SimpleNamespace(env=env, enterprise_mock_data_enabled=enabled))
    monkeypatch.setattr(app_config, "get_settings", lambda: fake)


async def _call_all_tools() -> list[str]:
    leave = await query_leave_balance.ainvoke({"employee_id": ""})
    reimburse = await query_reimbursement_status.ainvoke({"form_no": ""})
    profile = await get_employee_profile.ainvoke({"employee_id": ""})
    return [leave, reimburse, profile]


@pytest.mark.asyncio
async def test_production_refuses_to_serve_mock_hr_data(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_settings(monkeypatch, env="production")
    set_current_identity(Identity(tenant_id="xinenhua_group", user_id="emp_001", role="end_user"))

    results = await _call_all_tools()

    for text in results:
        assert "未接入" in text, text
        for marker in _MOCK_PII_MARKERS:
            assert marker not in text, f"生产环境泄露 mock 数据 {marker}: {text}"


@pytest.mark.asyncio
async def test_production_flag_cannot_re_enable_mock_data(monkeypatch: pytest.MonkeyPatch) -> None:
    """即使显式把开关打开，production 也必须 fail-closed。"""
    _patch_settings(monkeypatch, env="production", enabled=True)
    set_current_identity(Identity(tenant_id="xinenhua_group", user_id="emp_001", role="end_user"))

    text = await query_leave_balance.ainvoke({"employee_id": ""})

    assert "未接入" in text
    assert "张明" not in text


@pytest.mark.asyncio
async def test_development_keeps_demo_data(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_settings(monkeypatch, env="development")
    set_current_identity(Identity(tenant_id="xinenhua_group", user_id="emp_001", role="end_user"))

    text = await query_leave_balance.ainvoke({"employee_id": ""})

    assert "员工考勤休假信息" in text
    assert "剩余年假" in text


@pytest.mark.asyncio
async def test_explicit_disable_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_settings(monkeypatch, env="development", enabled=False)
    set_current_identity(Identity(tenant_id="xinenhua_group", user_id="emp_001", role="end_user"))

    text = await query_leave_balance.ainvoke({"employee_id": ""})

    assert "未接入" in text


@pytest.mark.asyncio
async def test_mock_identity_is_not_treated_as_self(monkeypatch: pytest.MonkeyPatch) -> None:
    """``张明``/``XEH202510018`` 是 mock 数据里的名字，不能当作"本人"绕过 IDOR 校验。"""
    _patch_settings(monkeypatch, env="development")
    set_current_identity(Identity(tenant_id="xinenhua_group", user_id="emp_001", role="end_user"))

    by_name = await query_leave_balance.ainvoke({"employee_id": "张明"})
    by_id = await query_leave_balance.ainvoke({"employee_id": "XEH202510018"})

    for text in (by_name, by_id):
        assert "权限受限" in text, text
