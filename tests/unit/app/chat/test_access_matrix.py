"""会话访问控制矩阵（回归锁定）。

目标是"把已经正确的行为钉住，把可疑的路径显式化"：
- 跨租户 / 同租户跨用户 / 历史无主会话，多租户开启时都必须 404；
- 流式入口必须在**重放缓冲之前**完成校验，且新会话放行；
- 单租户模式（``SECURITY_MULTI_TENANT_ENABLED=false``）当前**不校验归属**，
  这是既有产品语义（前端用本地 ``user_key`` 而非登录态），本文件把它写成
  显式断言，配合 ``check_settings`` 的生产告警，避免"以为有校验"。

任何一个断言变化，都应被视为权限语义变更，而不是普通重构。
"""

from __future__ import annotations

from contextlib import asynccontextmanager

import pytest

from app.chat.access import (
    assert_session_access,
    assert_stream_session_access,
    get_owned_session,
    require_owned_session,
)
from app.common.exceptions import PipelineRAGFrameException
from app.common.tenant import Identity
from app.config import get_settings
from app.db.models.conversation import ConversationSession

settings = get_settings()


class _Result:
    def __init__(self, row):
        self._row = row

    def scalar_one_or_none(self):
        return self._row


class _DB:
    def __init__(self, row):
        self._row = row

    async def execute(self, _stmt):
        return _Result(self._row)


def _session(tenant: str = "t1", owner: str = "u1") -> ConversationSession:
    return ConversationSession(
        id=101,
        conversation_id="conv_101",
        tenant_id=tenant,
        user_id=owner,
        title="会话",
        created_at=None,
    )


def _identity(tenant: str = "t1", user: str = "u1", role: str = "end_user") -> Identity:
    return Identity(tenant_id=tenant, user_id=user, role=role, authenticated=True)


@pytest.fixture(autouse=True)
def _isolation_on(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings.security, "multi_tenant_enabled", True)
    monkeypatch.setattr(
        settings.security, "legacy_unowned_sessions_visible_to_platform_admin", True
    )
    yield


# ── 1. 跨租户 / 跨用户 ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_cross_tenant_is_404() -> None:
    db = _DB(_session(tenant="t1"))
    with pytest.raises(PipelineRAGFrameException) as exc:
        await require_owned_session(db, "conv_101", _identity(tenant="t2"))
    assert exc.value.code == 404


@pytest.mark.asyncio
async def test_cross_user_same_tenant_is_404() -> None:
    db = _DB(_session(tenant="t1", owner="u1"))
    with pytest.raises(PipelineRAGFrameException) as exc:
        await require_owned_session(db, "conv_101", _identity(tenant="t1", user="u2"))
    assert exc.value.code == 404


@pytest.mark.asyncio
async def test_owner_ok_and_missing_session_is_none() -> None:
    assert await get_owned_session(_DB(_session()), "conv_101", _identity()) is not None
    assert await get_owned_session(_DB(None), "conv_101", _identity()) is None


# ── 2. 历史无主会话（owner 为空） ──────────────────────────────────────


@pytest.mark.asyncio
async def test_unowned_session_invisible_to_end_user() -> None:
    db = _DB(_session(tenant="t1", owner=""))
    with pytest.raises(PipelineRAGFrameException):
        await require_owned_session(db, "conv_101", _identity(role="end_user"))


@pytest.mark.asyncio
async def test_unowned_session_visible_to_platform_admin_by_flag() -> None:
    db = _DB(_session(tenant="t1", owner=""))
    ident = _identity(role="platform_admin")
    assert await get_owned_session(db, "conv_101", ident) is not None


@pytest.mark.asyncio
async def test_unowned_session_hidden_from_admin_when_flag_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        settings.security, "legacy_unowned_sessions_visible_to_platform_admin", False
    )
    db = _DB(_session(tenant="t1", owner=""))
    assert await get_owned_session(db, "conv_101", _identity(role="platform_admin")) is None


@pytest.mark.asyncio
async def test_null_tenant_treated_as_default() -> None:
    """session.tenant_id 为 NULL 的存量行按 "default" 处理，不得因此放行跨租户。"""
    db = _DB(_session(tenant=None, owner="u1"))  # type: ignore[arg-type]
    assert await get_owned_session(db, "conv_101", _identity(tenant="default")) is not None
    assert await get_owned_session(db, "conv_101", _identity(tenant="t1")) is None


# ── 3. 流式入口：重放前校验 ───────────────────────────────────────────


def _factory(row):
    @asynccontextmanager
    async def _ctx():
        yield _DB(row)

    return _ctx


@pytest.mark.asyncio
async def test_stream_access_rejects_foreign_session(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "app.db.session.get_session_factory", lambda: _factory(_session(owner="u1"))
    )
    with pytest.raises(PipelineRAGFrameException) as exc:
        await assert_stream_session_access("conv_101", _identity(user="u2"))
    assert exc.value.code == 404


@pytest.mark.asyncio
async def test_stream_access_allows_new_session(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.db.session.get_session_factory", lambda: _factory(None))
    await assert_stream_session_access("conv_brand_new", _identity())


@pytest.mark.asyncio
async def test_stream_access_requires_initialized_store(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.db.session.get_session_factory", lambda: None)
    with pytest.raises(PipelineRAGFrameException) as exc:
        await assert_stream_session_access("conv_101", _identity())
    assert exc.value.code == 503


# ── 4. 单租户模式：既有语义（无归属校验）显式化 ────────────────────────


@pytest.mark.asyncio
async def test_single_tenant_mode_skips_ownership(monkeypatch: pytest.MonkeyPatch) -> None:
    """关闭多租户时，任何调用方都能按 conversation_id 取到会话。

    这不是"安全"，而是既有产品语义（未登录演示/内网单租户部署）。
    生产环境若保持关闭，``check_settings`` 会给出显式告警。
    """
    monkeypatch.setattr(settings.security, "multi_tenant_enabled", False)
    db = _DB(_session(tenant="t1", owner="u1"))
    stranger = _identity(tenant="t9", user="u9")

    assert await get_owned_session(db, "conv_101", stranger) is not None
    await assert_session_access(db, "conv_101", stranger)
    await assert_stream_session_access("conv_101", stranger)
