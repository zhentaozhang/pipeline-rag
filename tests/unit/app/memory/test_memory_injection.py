"""用户事实记忆注入（app.memory.injection）：三道关必须都成立才注入。

1. 开关关闭 → 不注入（隐私默认）；
2. 模式不在 RETRIEVAL / REACT_AGENT → 不注入（避免污染澄清/图谱 prompt）；
3. embedding 或 pgvector 失败 → 降级为不注入，绝不抛。

另外注入只写 plan.user_memory_context，不许改 plan.mode —— 调用方紧接着按 mode 分派执行器。
"""

from types import SimpleNamespace

import pytest

from app.common.enums import ExecutionMode
from app.memory import injection as memory_injection


def _settings(enabled: bool = True, top_k: int = 3, max_tokens: int = 400):
    return SimpleNamespace(
        fact_memory=SimpleNamespace(
            enabled=enabled, retrieval_top_k=top_k, inject_max_tokens=max_tokens
        )
    )


def _plan(mode=ExecutionMode.RETRIEVAL, original_question: str = "原始问题"):
    return SimpleNamespace(mode=mode, original_question=original_question, user_memory_context=[])


@pytest.fixture
def store_stub(monkeypatch):
    """把 FactMemoryStore 与 embedding provider 换成可观测桩。"""
    calls: dict[str, list] = {"retrieve": [], "embed": [], "index": []}

    class _Store:
        async def retrieve(self, conversation_id, vector, top_k, user_key=None):
            calls["retrieve"].append((conversation_id, vector, top_k, user_key))
            return ["用户偏好简洁回答"]

        async def index_summary(self, conversation_id, user_key=None):
            calls["index"].append((conversation_id, user_key))
            return "长期记忆账上有 1 条（preference×1）"

    class _Provider:
        async def embed_batch(self, texts):
            calls["embed"].append(list(texts))
            return [[0.1, 0.2]]

    monkeypatch.setattr("app.memory.facts.FactMemoryStore", lambda: _Store())
    monkeypatch.setattr("app.infra.embedding.get_embedding_provider", lambda: _Provider())
    return calls


class TestGuards:
    async def test_disabled_switch_returns_zero(self, store_stub):
        plan = _plan()
        count = await memory_injection.inject_user_memory(
            plan=plan,
            question="问",
            conversation_id="conv-1",
            task=SimpleNamespace(user_key=None),
            settings=_settings(enabled=False),
        )
        assert count == 0
        assert plan.user_memory_context == []
        assert store_stub["embed"] == []

    @pytest.mark.parametrize(
        "mode",
        [
            ExecutionMode.CLARIFICATION,
            ExecutionMode.REFUSAL,
            ExecutionMode.GRAPH_ONLY,
            ExecutionMode.OPEN_CHAT,
            ExecutionMode.MULTI_AGENT,
        ],
    )
    async def test_non_injectable_modes_are_skipped(self, store_stub, mode):
        plan = _plan(mode=mode)
        count = await memory_injection.inject_user_memory(
            plan=plan,
            question="问",
            conversation_id="conv-1",
            task=SimpleNamespace(user_key=None),
            settings=_settings(),
        )
        assert count == 0
        assert plan.user_memory_context == []
        assert store_stub["retrieve"] == []


class TestInjection:
    @pytest.mark.parametrize("mode", [ExecutionMode.RETRIEVAL, ExecutionMode.REACT_AGENT])
    async def test_facts_are_written_into_plan(self, store_stub, mode):
        plan = _plan(mode=mode)
        count = await memory_injection.inject_user_memory(
            plan=plan,
            question="我的偏好是什么",
            conversation_id="conv-1",
            task=SimpleNamespace(user_key="feishu-open-id"),
            settings=_settings(top_k=3),
        )
        assert count == 1
        assert plan.user_memory_context == ["用户偏好简洁回答"]
        assert store_stub["embed"] == [["我的偏好是什么"]]
        # 用户维度必须透传，否则会把别人的事实注进来
        assert store_stub["retrieve"][0][3] == "feishu-open-id"
        assert store_stub["retrieve"][0][2] == 3

    async def test_mode_is_never_rewritten(self, store_stub):
        plan = _plan(mode=ExecutionMode.RETRIEVAL)
        await memory_injection.inject_user_memory(
            plan=plan,
            question="问",
            conversation_id="conv-1",
            task=SimpleNamespace(user_key=None),
            settings=_settings(),
        )
        assert plan.mode == ExecutionMode.RETRIEVAL

    async def test_falls_back_to_original_question_when_blank(self, store_stub):
        await memory_injection.inject_user_memory(
            plan=_plan(original_question="原始问题"),
            question="",
            conversation_id="conv-1",
            task=SimpleNamespace(user_key=None),
            settings=_settings(),
        )
        assert store_stub["embed"] == [["原始问题"]]

    async def test_empty_embedding_returns_zero(self, store_stub, monkeypatch):
        class _Empty:
            async def embed_batch(self, texts):
                return []

        monkeypatch.setattr("app.infra.embedding.get_embedding_provider", lambda: _Empty())
        plan = _plan()
        count = await memory_injection.inject_user_memory(
            plan=plan,
            question="问",
            conversation_id="conv-1",
            task=SimpleNamespace(user_key=None),
            settings=_settings(),
        )
        assert count == 0
        assert plan.user_memory_context == []

    async def test_failure_is_swallowed(self, store_stub, monkeypatch):
        class _Boom:
            async def embed_batch(self, texts):
                raise RuntimeError("pgvector 挂了")

        monkeypatch.setattr("app.infra.embedding.get_embedding_provider", lambda: _Boom())
        plan = _plan()
        count = await memory_injection.inject_user_memory(
            plan=plan,
            question="问",
            conversation_id="conv-1",
            task=SimpleNamespace(user_key=None),
            settings=_settings(),
        )
        assert count == 0
        assert plan.user_memory_context == []
