"""聊天端认证的 HTTP 请求 / 响应体。"""

from pydantic import BaseModel, Field

__all__ = ["ChatLoginRequest", "ChatTokenResponse"]


class ChatLoginRequest(BaseModel):
    """按租户编码 + 用户名密码登录"""

    tenant_code: str = Field(..., alias="tenantCode", min_length=1, max_length=64)
    username: str = Field(..., min_length=1, max_length=128)
    password: str = Field(..., min_length=1, max_length=256)
    model_config = {"populate_by_name": True}


class ChatTokenResponse(BaseModel):
    """聊天端登录成功后返回的令牌

    字段名本身就是前端读取的 JSON 键（camelCase），因此不用 camelCase 基类。
    """

    tenantId: str
    tenantName: str
    userId: str
    username: str
    displayName: str
    role: str
    token: str
    tokenType: str = "bearer"
    tokenExpireMinutes: int
