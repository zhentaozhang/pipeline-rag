from __future__ import annotations

from app.common.tenant import (
    DEFAULT_TENANT,
    SYSTEM_IDENTITY,
    Identity,
    get_current_identity,
    identity_scope,
    reset_identity,
    set_identity,
)


def test_default_identity_is_system():
    assert get_current_identity() == SYSTEM_IDENTITY
    assert SYSTEM_IDENTITY.tenant_id == DEFAULT_TENANT


def test_identity_scope_isolated_and_restored():
    custom = Identity(tenant_id="t1", user_id="u1", role="end_user", authenticated=True)
    with identity_scope(custom):
        assert get_current_identity() == custom
    assert get_current_identity() == SYSTEM_IDENTITY


def test_nested_scope_restores_outer_identity():
    outer = Identity(tenant_id="t1", user_id="u1", role="end_user", authenticated=True)
    inner = Identity(tenant_id="t2", user_id="u2", role="end_user", authenticated=True)
    with identity_scope(outer):
        with identity_scope(inner):
            assert get_current_identity() == inner
        assert get_current_identity() == outer


def test_set_and_reset_identity_token():
    identity = Identity(tenant_id="t9", user_id="u9", role="end_user", authenticated=True)
    token = set_identity(identity)
    try:
        assert get_current_identity() == identity
    finally:
        reset_identity(token)
    assert get_current_identity() == SYSTEM_IDENTITY
