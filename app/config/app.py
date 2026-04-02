"""应用级配置（运行模式、预览开关等）。"""

from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict

from app.config.base import _ENV_FILE


class AppSettings(BaseSettings):
    """FastAPI 应用基础配置"""

    env: Literal["development", "production", "testing"] = "development"
    debug: bool = False
    host: str = "0.0.0.0"
    port: int = 8080
    api_key: str = ""
    # 内部业务 Skill（app/mcp/skills/enterprise_business.py）内置演示档案。
    # APP_ENV=production 时恒不可用（见 _mock_data_enabled），避免把虚构的员工/
    # 报销记录当成真实业务事实返回给用户。
    enterprise_mock_data_enabled: bool = True
    # /metrics 鉴权令牌（APP_METRICS_AUTH_TOKEN）。为空时仅允许本机访问，
    # 非本机请求一律 403，避免指标（流量结构/模型名/错误分布）在公网裸奔。
    metrics_auth_token: str = ""
    # 单个 HTTP 请求体的上限（字节）。默认 64MB：文档上传最大约 50MB，
    # 留出 multipart 边界与其它字段的余量；zip 归档走同一上限。
    # 设为 0 关闭限制（不推荐）。
    max_request_body_bytes: int = 64 * 1024 * 1024
    cors_origins: list[str] = [
        "http://localhost:5173",
        "http://localhost:8080",
        "http://127.0.0.1:5173",
        "http://127.0.0.1:8080",
    ]

    model_config = SettingsConfigDict(env_prefix="APP_", env_file=_ENV_FILE, extra="ignore")


class PreviewModeSettings(BaseSettings):
    """线上演示只读模式"""

    enabled: bool = False
    message: str = "当前环境为只读展示模式，仅开放浏览与检索能力"

    model_config = SettingsConfigDict(env_prefix="PREVIEW_", env_file=_ENV_FILE, extra="ignore")
