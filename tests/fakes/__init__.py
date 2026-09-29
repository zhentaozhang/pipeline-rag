"""LLM / Langfuse / DB 共享测试替身（唯一入口）。

历史问题：同一个概念散落成 `FakeClient`（12 份）、`_FakeDb`（10 份）、
`_FakeResult`（9 份）、`FakeEs`/`_FakeES`（16 份），每个文件各写一版，
读代码时要先比对"这个 FakeClient 和上一个是不是同一个东西"。

约定（新增测试必须遵守）：
1. 需要替身时先看 `tests/fakes/` 里有没有，没有再新增到对应模块，**不要**在测试文件里
   定义新的 `class _Fake*`。
2. 替身必须与真实对象的"被调用面"一致，多出来的方法允许，缺方法不允许。
3. 语义不同的替身（例如固定报错的 Redis、按 SQL 文本分派的 session）留在测试文件内，
   因为它们的差异本身就是断言的一部分。

模块划分与真实依赖一一对应：`llm`（OpenAI 兼容客户端）、`observability`（Tracer）、
`langfuse`（Langfuse client/observation）、`db`（AsyncSession/Result）。
"""

from tests.fakes.db import FakeResult, FakeSession
from tests.fakes.langfuse import FakeObservation, FakeRecordingClient
from tests.fakes.llm import FakeChatResponse, FakeLLMClient
from tests.fakes.observability import FakeTracer

__all__ = [
    "FakeChatResponse",
    "FakeLLMClient",
    "FakeObservation",
    "FakeRecordingClient",
    "FakeResult",
    "FakeSession",
    "FakeTracer",
]
