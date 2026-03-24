"""统一响应格式 + camelCase 基类。

ApiResponse 负责构造响应字典，ApiEnvelope 负责声明结构（OpenAPI + 校验）；
两者并存的理由见 docs/engineering-notes.md「app/api/schemas/response.py」。
"""

from typing import Any, Generic, TypeVar

from app.contracts.base import CamelModel

__all__ = ["ApiEnvelope", "ApiResponse", "CamelModel", "DataT"]


DataT = TypeVar("DataT")


# CamelModel 的唯一实现在 app/contracts/base.py：service 也要用它构造 DTO，
# 放在 api 层会让 service 反向依赖 api。这里保留 re-export，兼容既有 import。


class ApiResponse:
    """与前端约定的统一响应格式：{code, data, message}"""

    @staticmethod
    def ok(data: Any = None, message: str | None = None) -> dict[str, Any]:
        return {"code": 0, "data": data, "message": message}

    @staticmethod
    def fail(message: str = "error", code: int = -100) -> dict:
        return {"code": code, "data": None, "message": message}


class ApiEnvelope(CamelModel, Generic[DataT]):
    """ApiResponse 的 pydantic 形式，用于 response_model=。

    三个字段名都是单词，to_camel 不会改动，因此信封层 JSON 键与字段名一致。"""

    code: int = 0
    data: DataT | None = None
    message: str | None = None
