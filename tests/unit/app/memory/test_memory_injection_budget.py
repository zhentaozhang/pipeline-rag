"""注入层的三个纯函数 + 预算/索引/拒答三条分支（app.memory.injection）。

为什么单独一组：inject_user_memory 的三道关已有测试，但「预算怎么截」「什么时候给
拒答出口」「索引行空着算什么」是纯函数级契约，用 DB 桩测不到。
"""

from types import SimpleNamespace

from app.memory.injection import (
    fit_memory_budget,
    looks_like_memory_question,
)


class TestLooksLikeMemoryQuestion:
    def test_hits_self_reference(self):
        assert looks_like_memory_question("我之前说过用什么数据库吗") is True
        assert looks_like_memory_question("还记得我的偏好吗") is True
        assert looks_like_memory_question("Do you remember my preference?") is True

    def test_ignores_ordinary_question(self):
        assert looks_like_memory_question("年假有几天") is False
        assert looks_like_memory_question("") is False
        assert looks_like_memory_question(None) is False


class TestFitMemoryBudget:
    def test_keeps_order_and_drops_tail(self):
        facts = ["甲" * 30, "乙" * 30, "丙" * 30]
        kept = fit_memory_budget(facts, 30)
        # 按距离顺序装填，装不下的从尾部整体丢弃（不做部分截断）
        assert kept == facts[: len(kept)]
        assert len(kept) < len(facts)

    def test_zero_budget_keeps_nothing(self):
        assert fit_memory_budget(["用户偏好简洁"], 0) == []
        assert fit_memory_budget(["用户偏好简洁"], -1) == []

    def test_all_fit_returns_all(self):
        facts = ["偏好简洁", "后端工程师"]
        assert fit_memory_budget(facts, 400) == facts

    def test_empty_facts(self):
        assert fit_memory_budget([], 400) == []


class TestPlanFields:
    async def test_index_line_written_when_facts_empty(self, monkeypatch):
        """账上没取到正文时仍要给出索引行，方便模型改问用户。"""
        from app.memory import injection as memory_injection

        class _Store:
            async def retrieve(self, *a, **kw):
                return []

            async def index_summary(self, conversation_id, user_key=None):
                return "长期记忆账上有 3 条（preference×3）"

        class _Provider:
            async def embed_batch(self, texts):
                return [[0.1, 0.2]]

        monkeypatch.setattr("app.memory.facts.FactMemoryStore", lambda: _Store())
        monkeypatch.setattr("app.infra.embedding.get_embedding_provider", lambda: _Provider())
        plan = SimpleNamespace(
            mode=memory_injection.ExecutionMode.RETRIEVAL,
            original_question="问",
            user_memory_context=[],
        )
        count = await memory_injection.inject_user_memory(
            plan=plan,
            question="年假有几天",
            conversation_id="conv-1",
            task=SimpleNamespace(user_key=None),
            settings=SimpleNamespace(
                fact_memory=SimpleNamespace(enabled=True, retrieval_top_k=3, inject_max_tokens=400)
            ),
        )
        assert count == 0
        assert plan.user_memory_index.startswith("长期记忆账上有")
        assert plan.user_memory_abstention is False

    async def test_abstention_only_for_memory_seeking_question(self, monkeypatch):
        """账上为空 + 用户在追问自己 → 开拒答出口；普通问题不开。"""
        from app.memory import injection as memory_injection

        class _Store:
            async def retrieve(self, *a, **kw):
                return []

            async def index_summary(self, conversation_id, user_key=None):
                return ""

        class _Provider:
            async def embed_batch(self, texts):
                return [[0.1, 0.2]]

        monkeypatch.setattr("app.memory.facts.FactMemoryStore", lambda: _Store())
        monkeypatch.setattr("app.infra.embedding.get_embedding_provider", lambda: _Provider())
        settings = SimpleNamespace(
            fact_memory=SimpleNamespace(enabled=True, retrieval_top_k=3, inject_max_tokens=400)
        )

        def _plan():
            return SimpleNamespace(
                mode=memory_injection.ExecutionMode.RETRIEVAL,
                original_question="问",
                user_memory_context=[],
            )

        remembered = _plan()
        await memory_injection.inject_user_memory(
            plan=remembered,
            question="我之前说过的技术栈是什么",
            conversation_id="conv-1",
            task=SimpleNamespace(user_key=None),
            settings=settings,
        )
        assert remembered.user_memory_abstention is True

        ordinary = _plan()
        await memory_injection.inject_user_memory(
            plan=ordinary,
            question="年假有几天",
            conversation_id="conv-1",
            task=SimpleNamespace(user_key=None),
            settings=settings,
        )
        assert ordinary.user_memory_abstention is False

    async def test_facts_clipped_by_budget(self, monkeypatch):
        """注入条数受 inject_max_tokens 约束，不会把整本账塞进 prompt。"""
        from app.memory import injection as memory_injection

        long_fact = "用户偏好" + "很长的描述" * 20

        class _Store:
            async def retrieve(self, *a, **kw):
                return [long_fact, long_fact, long_fact]

            async def index_summary(self, conversation_id, user_key=None):
                return ""

        class _Provider:
            async def embed_batch(self, texts):
                return [[0.1, 0.2]]

        monkeypatch.setattr("app.memory.facts.FactMemoryStore", lambda: _Store())
        monkeypatch.setattr("app.infra.embedding.get_embedding_provider", lambda: _Provider())
        plan = SimpleNamespace(
            mode=memory_injection.ExecutionMode.RETRIEVAL,
            original_question="问",
            user_memory_context=[],
        )
        count = await memory_injection.inject_user_memory(
            plan=plan,
            question="问",
            conversation_id="conv-1",
            task=SimpleNamespace(user_key=None),
            settings=SimpleNamespace(
                fact_memory=SimpleNamespace(enabled=True, retrieval_top_k=3, inject_max_tokens=20)
            ),
        )
        assert count == 0
        assert plan.user_memory_context == []
