"""T19-1：生产环境的默认凭据必须在启动时判死。

现状（审查证据）：
- app/config/security.py 的默认 JWT secret / admin 口令只做 `warnings.warn`，
  且仅在"精确等于哨兵值"时告警；`.env.example` 里的 `change-me-jwt-secret-key`
  与代码哨兵不同 → 连 warning 都不触发。
- app/config/selfcheck.py 完全不检查 JWT / admin 口令 / LLM key。
- app/main.py 启动时会用该口令创建 admin 账号。

契约：
- APP_ENV=production 且凭据是占位值/过短 → fatal（启动失败，杜绝带着默认口令上线）
- 非 production → 只告警（本地开发不应被拦住）
- 配置对象缺该分组时不产生任何结论（保持既有自检用例的 `warnings == ()`）
"""

from __future__ import annotations

from types import SimpleNamespace

from app.config.selfcheck import check_settings


def _settings(
    *,
    env: str = "production",
    secret: str,
    password: str,
    api_key: str = "sk-real",
    security: SimpleNamespace | None = None,
):
    return SimpleNamespace(
        app=SimpleNamespace(env=env),
        jwt=SimpleNamespace(secret_key=secret, admin_password=password),
        llm=SimpleNamespace(api_key=api_key),
        **({"security": security} if security is not None else {}),
    )


_STRONG_SECRET = "8f3c1d6a9b2e4f70a1c5d8e2b6f9a3c7"  # 32 字符
_STRONG_PASSWORD = "Tz9!qLm2#Vx7$Rb4"


def test_production_with_default_secret_is_fatal() -> None:
    result = check_settings(
        _settings(
            secret="pipeline-rag-admin-token-secret-change-me",
            password=_STRONG_PASSWORD,
        )
    )
    assert any("JWT_SECRET_KEY" in item for item in result.fatal)
    assert not result.warnings


def test_production_with_example_placeholder_secret_is_fatal() -> None:
    result = check_settings(_settings(secret="change-me-jwt-secret-key", password=_STRONG_PASSWORD))
    assert any("JWT_SECRET_KEY" in item for item in result.fatal)


def test_production_with_short_secret_is_fatal() -> None:
    result = check_settings(_settings(secret="short-secret", password=_STRONG_PASSWORD))
    assert any("JWT_SECRET_KEY" in item and "长度" in item for item in result.fatal)


def test_production_with_default_admin_password_is_fatal() -> None:
    result = check_settings(_settings(secret=_STRONG_SECRET, password="admin123456"))
    assert any("JWT_ADMIN_PASSWORD" in item for item in result.fatal)


def test_production_without_llm_key_is_fatal() -> None:
    result = check_settings(_settings(secret=_STRONG_SECRET, password=_STRONG_PASSWORD, api_key=""))
    assert any("LLM_API_KEY" in item for item in result.fatal)


def test_development_with_defaults_only_warns() -> None:
    result = check_settings(
        _settings(
            env="development",
            secret="pipeline-rag-admin-token-secret-change-me",
            password="admin123456",
            api_key="",
        )
    )
    assert result.fatal == ()
    assert len(result.warnings) == 3


def test_strong_credentials_produce_no_findings() -> None:
    result = check_settings(_settings(secret=_STRONG_SECRET, password=_STRONG_PASSWORD))
    assert result.fatal == ()
    assert result.warnings == ()


def test_missing_security_groups_are_skipped() -> None:
    """既有自检用例只构造 chunk/es/redis/memory/rate_limit，不能因此新增告警。"""
    result = check_settings(SimpleNamespace())
    assert result.fatal == ()
    assert result.warnings == ()


# ── 租户模式告警（T20）：把"单租户 = 无认证"的暴露面说到明面上 ──────────────


def _security(*, multi_tenant: bool, legacy_visible: bool = True) -> SimpleNamespace:
    return SimpleNamespace(
        multi_tenant_enabled=multi_tenant,
        legacy_unowned_sessions_visible_to_platform_admin=legacy_visible,
    )


def test_production_single_tenant_mode_warns() -> None:
    result = check_settings(
        _settings(
            secret=_STRONG_SECRET,
            password=_STRONG_PASSWORD,
            security=_security(multi_tenant=False),
        )
    )
    assert result.fatal == ()
    assert any("SECURITY_MULTI_TENANT_ENABLED=false" in item for item in result.warnings)


def test_production_single_tenant_mode_warning_is_not_fatal() -> None:
    """单租户是合法部署形态，只提醒，不阻断启动。"""
    result = check_settings(
        _settings(
            secret=_STRONG_SECRET,
            password=_STRONG_PASSWORD,
            security=_security(multi_tenant=False),
        )
    )
    assert result.fatal == ()


def test_production_legacy_unowned_flag_warns() -> None:
    result = check_settings(
        _settings(
            secret=_STRONG_SECRET,
            password=_STRONG_PASSWORD,
            security=_security(multi_tenant=True, legacy_visible=True),
        )
    )
    assert any("LEGACY_UNOWNED" in item for item in result.warnings)


def test_production_hardened_tenant_mode_has_no_warning() -> None:
    result = check_settings(
        _settings(
            secret=_STRONG_SECRET,
            password=_STRONG_PASSWORD,
            security=_security(multi_tenant=True, legacy_visible=False),
        )
    )
    assert result.warnings == ()


def test_development_single_tenant_mode_does_not_warn() -> None:
    result = check_settings(
        _settings(
            env="development",
            secret=_STRONG_SECRET,
            password=_STRONG_PASSWORD,
            security=_security(multi_tenant=False),
        )
    )
    assert result.warnings == ()
