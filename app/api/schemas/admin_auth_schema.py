"""管理端认证的 HTTP 请求 / 响应体。"""

from pydantic import BaseModel

__all__ = ["LoginRequest", "TokenResponse"]


class LoginRequest(BaseModel):
    """管理端登录"""

    username: str
    password: str


class TokenResponse(BaseModel):
    """管理端登录成功后返回的令牌

    字段名本身就是前端读取的 JSON 键（camelCase），因此不用 camelCase 基类。
    """

    username: str
    token: str
    token_type: str = "bearer"
    tokenExpireMinutes: int  # token 过期时间（分钟）
    tenantId: str | None = None
    role: str = "platform_admin"
