"""OpenAI 兼容客户端的共享替身。

覆盖生产代码里 `client.chat.completions.create(...)` 这一条调用面：
```python
client = FakeLLMClient(content='{"action": "block"}')
monkeypatch.setattr(module, "get_chat_client", lambda: client)
...
assert client.calls[0]["max_tokens"] == 200
```
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any


class FakeChatResponse:
    """`chat.completions.create` 的返回值：只有一个 content 有意义。"""

    def __init__(self, content: str | None) -> None:
        self.choices = [SimpleNamespace(message=SimpleNamespace(content=content))]


class FakeLLMClient:
    """可编程 LLM 客户端。

    Args:
        content: `create` 返回的 message.content。
        error: 非 None 时 `create` 直接抛出该异常（用于断言"降级/不调用"）。
        base_url: 部分被测代码会读它做 URL 拼接。
    """

    def __init__(
        self,
        content: str | None = None,
        error: Exception | None = None,
        base_url: str | None = None,
    ) -> None:
        self.content = content
        self.error = error
        self.base_url = base_url or "https://api.openai.com"
        self.calls: list[dict[str, Any]] = []

    @property
    def chat(self) -> FakeLLMClient:
        return self

    @property
    def completions(self) -> FakeLLMClient:
        return self

    @property
    def call_count(self) -> int:
        """等价于 len(calls)，给只关心调用次数的断言用。"""
        return len(self.calls)

    async def create(self, **kwargs: Any) -> FakeChatResponse:
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return FakeChatResponse(self.content)
