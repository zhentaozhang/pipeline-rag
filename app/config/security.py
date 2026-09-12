"""JWT 与安全相关配置。"""

import warnings

from pydantic_settings import BaseSettings, SettingsConfigDict

from app.config.base import _ENV_FILE


class JWTSettings(BaseSettings):
    """JWT 认证配置"""

    # 空字符串表示"未配置"：HS256 用空密钥签名等于任何人都能伪造令牌，
    # 因此不再提供可用的默认值。app/config/selfcheck.py 在启动自检里判空
    # （生产 fatal），签发/校验路径也会在密钥为空时直接拒绝。
    secret_key: str = ""
    algorithm: str = "HS256"
    expire_minutes: int = 480
    admin_username: str = "admin"
    # 空字符串表示"不自动创建管理员"：过去默认 admin123456 会让任何照抄
    # .env.example 的部署都存在一个全网可登录的后台账号。
    admin_password: str = ""
    deny_on_redis_error: bool = False
    # 管理端与聊天端使用不同 audience，避免两种 token 互相冒用
    admin_audience: str = "pipeline-rag-admin"
    chat_audience: str = "pipeline-rag-chat"

    def model_post_init(self, __context) -> None:
        if not self.secret_key.strip():
            warnings.warn(
                "JWT secret_key 未配置，无法签发/校验令牌；请设置 JWT_SECRET_KEY",
                stacklevel=2,
            )
        if not self.admin_password.strip():
            warnings.warn(
                "JWT admin_password 未配置，启动时不会自动创建管理员账号；"
                "请设置 JWT_ADMIN_PASSWORD 或用脚本建号",
                stacklevel=2,
            )

    model_config = SettingsConfigDict(env_prefix="JWT_", env_file=_ENV_FILE, extra="ignore")


class SecuritySettings(BaseSettings):
    """安全与租户配置"""

    # 开启多租户数据隔离：鑫恩华集团母公司与 24 个园区载体数据物理/逻辑分域
    multi_tenant_enabled: bool = True
    # 开启后，历史遗留 user_id 为空的会话仅平台管理员可见
    legacy_unowned_sessions_visible_to_platform_admin: bool = True

    model_config = SettingsConfigDict(env_prefix="SECURITY_", env_file=_ENV_FILE, extra="ignore")
