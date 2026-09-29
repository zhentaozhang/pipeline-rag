"""P3 · 用户事实记忆（Mem0 式）：抽取解析 / 去重 / 注入渲染"""

import types
from types import SimpleNamespace

import pytest

from app.memory.facts import parse_extraction_response
from app.rag.assembly import PromptAssemblyService


def test_parse_extraction_response_json():
    raw = '[{"content": "用户是后端工程师", "category": "identity"}, {"content": "用户偏好简洁回答", "category": "preference"}]'
    facts = parse_extraction_response(raw)
    assert len(facts) == 2
    assert facts[0].content == "用户是后端工程师"
    assert facts[0].category == "identity"


def test_parse_with_code_fence():
    raw = '```json\\n[{"content": "用户喜欢 Python", "category": "preference"}]\\n```'
    facts = parse_extraction_response(raw)
    assert len(facts) == 1
    assert facts[0].category == "preference"


def test_parse_empty_and_noise():
    assert parse_extraction_response("") == []
    assert parse_extraction_response("没有任何可记忆信息") == []
    assert parse_extraction_response("[]") == []
    assert parse_extraction_response("not json at all") == []


def test_parse_filters_short_and_invalid():
    raw = '[{"content": "x", "category": "fact"}, {"content": "用户是测试工程师", "category": "unknown"}, "not-dict"]'
    facts = parse_extraction_response(raw)
    # "x" 太短过滤；unknown → fact；字符串元素忽略
    assert len(facts) == 1
    assert facts[0].content == "用户是测试工程师"
    assert facts[0].category == "fact"  # 非法 category 归一为 fact


def test_system_prompt_includes_user_memory(monkeypatch):

    fake_settings = types.SimpleNamespace(
        rag=types.SimpleNamespace(answer_system_prompt="", answer_history_max_chars=200),
        llm=types.SimpleNamespace(),
    )
    monkeypatch.setattr("app.rag.assembly.settings", fake_settings)
    svc = PromptAssemblyService()
    plan = SimpleNamespace(user_memory_context=["用户是后端工程师", "用户偏好简洁回答"])
    out = svc._build_system_prompt(plan)
    assert "用户是后端工程师" in out
    assert "跨轮记忆" in out


def test_system_prompt_without_memory_unchanged(monkeypatch):

    fake_settings = types.SimpleNamespace(
        rag=types.SimpleNamespace(answer_system_prompt="", answer_history_max_chars=200),
        llm=types.SimpleNamespace(),
    )
    monkeypatch.setattr("app.rag.assembly.settings", fake_settings)
    svc = PromptAssemblyService()
    out = svc._build_system_prompt(SimpleNamespace(user_memory_context=[]))
    assert "跨轮记忆" not in out


def test_agent_template_injects_user_memory():
    """Agent 执行器模板：user_memory 渲染进 system prompt"""
    from app.executors.agent import jinja_env

    template = jinja_env.get_template("agent_system.j2")
    out = template.render(
        context_summary="",
        current_date_text="2026-08-16",
        requires_current_date_anchoring=False,
        requires_fresh_search=False,
        skill_prompts="",
        user_memory=["用户是后端工程师", "用户偏好简洁回答"],
    )
    assert "已知的用户长期信息" in out
    assert "用户是后端工程师" in out
    assert "用户偏好简洁回答" in out

    # 无记忆时模板不输出该段
    out_empty = template.render(
        context_summary="",
        current_date_text="2026-08-16",
        requires_current_date_anchoring=False,
        requires_fresh_search=False,
        skill_prompts="",
        user_memory=[],
    )
    assert "已知的用户长期信息" not in out_empty


@pytest.mark.asyncio
async def test_retrieve_reads_only_current_rows(monkeypatch):
    """检索只读有效行：SQL 带双时间轴过滤，且不再按 category 折叠。"""
    from app.memory.facts import FactMemoryStore

    # 真实 SQL 已按距离升序返回，这里保持一致
    rows = [
        {"content": "身份是架构师", "dist": 0.1},
        {"content": "偏好简洁（旧，已作废）", "dist": 0.2},
        {"content": "偏好详细（新）", "dist": 0.3},
    ]

    async def fake_fetch(query, *args):
        assert "invalid_at IS NULL OR invalid_at > NOW()" in query
        return rows

    monkeypatch.setattr("app.infra.pg.fetch", fake_fetch)
    store = FactMemoryStore()
    results = await store.retrieve("conv-test", [0.1, 0.2], top_k=2)
    # 过滤交给 SQL 的时态条件；这里只按距离截断，不再做 category 折叠
    assert results == ["身份是架构师", "偏好简洁（旧，已作废）"]


class _Recorder:
    """记录 insert_many 触发的 SQL，按语句类型分桶。"""

    def __init__(self) -> None:
        self.executed: list[tuple[str, tuple]] = []
        self.count = 0
        self.invalidated = 0

    async def fetchval(self, query, *args):
        return self.count

    async def execute(self, query, *args):
        self.executed.append((" ".join(query.split()), args))
        if query.strip().startswith("UPDATE"):
            return f"UPDATE {self.invalidated}"
        return "INSERT 0 1"


def _patch_store(monkeypatch, recorder: _Recorder, embed: list[float] | None = None):
    from app.memory.facts import FactMemoryStore

    async def fake_embed_batch(texts):
        return [embed or [0.1, 0.2, 0.3] for _ in texts]

    monkeypatch.setattr("app.infra.pg.fetchval", recorder.fetchval)
    monkeypatch.setattr("app.infra.pg.execute", recorder.execute)
    store = FactMemoryStore()
    store._embedder = SimpleNamespace(embed_batch=fake_embed_batch)
    return store


@pytest.mark.asyncio
async def test_insert_many_appends_new_fact(monkeypatch):
    from app.memory.facts import UserFact

    recorder = _Recorder()
    store = _patch_store(monkeypatch, recorder)
    write = await store.insert_many("conv-1", [UserFact("用户是后端工程师", "identity")], 9)

    assert (write.inserted, write.superseded, write.duplicates) == (1, 0, 0)
    invalidations = [sql for sql, _ in recorder.executed if sql.startswith("UPDATE")]
    assert invalidations  # 同 category 会先尝试作废旧行（本例旧行数为 0）
    inserts = [
        sql for sql, _ in recorder.executed if sql.startswith("INSERT INTO public.user_fact_memory")
    ]
    assert len(inserts) == 1
    assert "valid_at" in inserts[0] and "source" in inserts[0]


@pytest.mark.asyncio
async def test_insert_many_supersedes_older_fact_in_same_category(monkeypatch):
    from app.memory.facts import UserFact

    recorder = _Recorder()
    recorder.invalidated = 1
    store = _patch_store(monkeypatch, recorder)
    write = await store.insert_many("conv-1", [UserFact("用户偏好详细回答", "preference")], 9)

    assert write.superseded == 1 and write.inserted == 1
    updates = [sql for sql, _ in recorder.executed if sql.startswith("UPDATE")]
    assert updates and "SET invalid_at = NOW()" in updates[0]
    assert "category = $3" in updates[0]


@pytest.mark.asyncio
async def test_insert_many_skips_near_duplicate(monkeypatch):
    from app.memory.facts import UserFact

    recorder = _Recorder()
    recorder.count = 1
    store = _patch_store(monkeypatch, recorder)
    write = await store.insert_many("conv-1", [UserFact("用户是后端工程师", "identity")], 9)

    assert (write.inserted, write.duplicates) == (0, 1)
    assert not [sql for sql, _ in recorder.executed if sql.startswith("INSERT")]


@pytest.mark.asyncio
async def test_insert_many_survives_embedding_failure(monkeypatch):
    from app.memory.facts import UserFact

    recorder = _Recorder()
    store = _patch_store(monkeypatch, recorder)

    async def boom(_texts):
        raise RuntimeError("embed down")

    store._embedder = SimpleNamespace(embed_batch=boom)
    write = await store.insert_many("conv-1", [UserFact("用户是后端工程师")], 9)
    assert write.inserted == 0 and recorder.executed == []
