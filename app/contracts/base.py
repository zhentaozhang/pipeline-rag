"""共享 pydantic 基类。

`CamelModel` 放在 contracts 而不是 `app/api/schemas`：它既被 HTTP 响应体使用，
也被跨层 DTO（会话视图等）使用。放在 api 层会让 service 反向依赖 api。
"""

from pydantic import BaseModel
from pydantic.alias_generators import to_camel

__all__ = ["CamelModel"]


class CamelModel(BaseModel):
    """字段名 snake_case、序列化 camelCase 的基类。

    - `alias_generator=to_camel`：JSON 输出 camelCase（前端约定）
    - `populate_by_name=True`：内部构造仍可用 snake_case 字段名
    - `from_attributes=True`：可从 ORM / 任意对象直接校验
    """

    model_config = {"alias_generator": to_camel, "populate_by_name": True, "from_attributes": True}
