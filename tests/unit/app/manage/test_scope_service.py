"""知识域 / 知识主题 / 主题-文档关联的服务层。

补测动机（第四轮 P1）：`app/manage/service/scope_service.py` 139 行 0% 覆盖。
这层负责多租户隔离（`_apply_tenant`）与软删除（`status=NO`），一旦漏掉一个 where
条件就会跨租户读写——而它此前没有任何测试。

用脚本化的假 session 而不是真库：被测对象只做「组 SQL → 执行 → 写属性 → commit」，
用真库反而要维护 schema 且跑得慢。
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import Select

from app.common.enums import BusinessStatus
from app.db.models.document import Document
from app.db.models.knowledge import KnowledgeScope, KnowledgeTopic, TopicDocumentRelation
from app.manage.service import scope_service as svc


class _Result:
    def __init__(self, scalar: Any = None, rows: list[Any] | None = None, rowcount: int = 0):
        self._scalar = scalar
        self._rows = rows if rows is not None else []
        self.rowcount = rowcount

    def scalar_one_or_none(self) -> Any:
        return self._scalar

    def scalars(self) -> _Result:
        return self

    def all(self) -> list[Any]:
        return self._rows

    def __iter__(self):
        return iter(self._rows)


class _ScriptedSession:
    """按顺序吐出预设结果；记录每条下发语句的文本"""

    def __init__(self, results: list[_Result] | None = None):
        self._results = list(results or [])
        self.statements: list[str] = []
        self.added: list[Any] = []
        self.commits = 0
        self.flushes = 0

    async def execute(self, stmt: Any, *args: Any, **kwargs: Any) -> _Result:
        self.statements.append(str(stmt))
        if self._results:
            return self._results.pop(0)
        return _Result()

    def add(self, obj: Any) -> None:
        self.added.append(obj)

    async def flush(self) -> None:
        self.flushes += 1

    async def commit(self) -> None:
        self.commits += 1


class TestApplyTenant:
    def test_adds_where_when_tenant_given(self):
        stmt = svc._apply_tenant(Select(KnowledgeScope), KnowledgeScope, "t1")
        assert "tenant_id" in str(stmt)

    def test_unchanged_when_tenant_missing(self):
        base = Select(KnowledgeScope)
        assert str(svc._apply_tenant(base, KnowledgeScope, None)) == str(base)

    def test_empty_string_tenant_is_noop(self):
        """空串必须当作"未指定"，否则会拼出 tenant_id = '' 查不到任何数据"""
        base = Select(KnowledgeScope)
        assert str(svc._apply_tenant(base, KnowledgeScope, "")) == str(base)


class TestAffectedRows:
    def test_reads_rowcount(self):
        assert svc._affected_rows(_Result(rowcount=3)) == 3

    def test_missing_rowcount_is_zero(self):
        assert svc._affected_rows(object()) == 0

    def test_none_rowcount_is_zero(self):
        assert svc._affected_rows(_Result(rowcount=None)) == 0


class TestListScopes:
    async def test_returns_active_scopes(self):
        rows = [KnowledgeScope(id=1, scope_code="a", scope_name="A")]
        session = _ScriptedSession([_Result(rows=rows)])
        assert await svc.list_scopes(session) == rows
        assert session.statements[0].lower().count("status") >= 1

    async def test_tenant_filter_applied(self):
        session = _ScriptedSession([_Result(rows=[])])
        await svc.list_scopes(session, tenant_id="t1")
        assert "tenant_id" in session.statements[0]


class TestSaveScope:
    async def test_creates_new_scope(self):
        session = _ScriptedSession([_Result(scalar=None)])
        result = await svc.save_scope(session, "deploy", "安装部署", description="d")
        created = [o for o in session.added if isinstance(o, KnowledgeScope)]
        assert len(created) == 1
        assert created[0].scope_code == "deploy"
        assert created[0].status == BusinessStatus.YES.value
        assert created[0].tenant_id == "default"
        assert result["scope_code"] == "deploy"
        assert session.commits == 1

    async def test_updates_existing_scope(self):
        existing = KnowledgeScope(id=1, scope_code="deploy", scope_name="旧名")
        session = _ScriptedSession([_Result(scalar=existing)])
        await svc.save_scope(session, "deploy", "新名", sort_order=5)
        assert existing.scope_name == "新名"
        assert existing.sort_order == 5
        assert session.added == []

    async def test_explicit_tenant_written_on_create(self):
        session = _ScriptedSession([_Result(scalar=None)])
        await svc.save_scope(session, "s", "S", tenant_id="t1")
        created = next(o for o in session.added if isinstance(o, KnowledgeScope))
        assert created.tenant_id == "t1"


class TestDeleteScope:
    async def test_soft_deletes_and_reports_hit(self):
        session = _ScriptedSession([_Result(rowcount=1)])
        assert await svc.delete_scope(session, "deploy") is True
        assert session.statements[0].lower().startswith("update")
        assert session.commits == 1

    async def test_missing_returns_false(self):
        session = _ScriptedSession([_Result(rowcount=0)])
        assert await svc.delete_scope(session, "nope") is False

    async def test_tenant_filter_applied(self):
        session = _ScriptedSession([_Result(rowcount=1)])
        await svc.delete_scope(session, "deploy", tenant_id="t1")
        assert "tenant_id" in session.statements[0]


class TestSaveTopic:
    async def test_raises_when_scope_missing(self):
        session = _ScriptedSession([_Result(scalar=None)])
        with pytest.raises(ValueError, match="Knowledge scope not found"):
            await svc.save_topic(session, "missing", "t1", "主题")

    async def test_creates_new_topic(self):
        scope = KnowledgeScope(id=1, scope_code="deploy", scope_name="安装")
        session = _ScriptedSession([_Result(scalar=scope), _Result(scalar=None)])
        result = await svc.save_topic(
            session, "deploy", "install", "安装步骤", answer_shape="ordered"
        )
        created = [o for o in session.added if isinstance(o, KnowledgeTopic)]
        assert len(created) == 1
        assert created[0].topic_code == "install"
        assert created[0].answer_shape == "ordered"
        assert result["topic_code"] == "install"
        assert result["scope_code"] == "deploy"

    async def test_updates_existing_topic(self):
        scope = KnowledgeScope(id=1, scope_code="deploy", scope_name="安装")
        topic = KnowledgeTopic(id=2, topic_code="install", topic_name="旧名")
        session = _ScriptedSession([_Result(scalar=scope), _Result(scalar=topic)])
        await svc.save_topic(session, "deploy", "install", "新名", sort_order=9)
        assert topic.topic_name == "新名"
        assert topic.sort_order == 9
        assert session.added == []


class TestDeleteTopic:
    async def test_reports_hit(self):
        session = _ScriptedSession([_Result(rowcount=2)])
        assert await svc.delete_topic(session, "install") is True

    async def test_reports_miss(self):
        session = _ScriptedSession([_Result(rowcount=0)])
        assert await svc.delete_topic(session, "install") is False


class TestBindTopicToScope:
    async def test_false_when_scope_missing(self):
        session = _ScriptedSession([_Result(scalar=None)])
        assert await svc.bind_topic_to_scope(session, "s", "t") is False

    async def test_false_when_topic_missing(self):
        scope = KnowledgeScope(id=1, scope_code="s", scope_name="S")
        session = _ScriptedSession([_Result(scalar=scope), _Result(scalar=None)])
        assert await svc.bind_topic_to_scope(session, "s", "t") is False

    async def test_rebinds_topic(self):
        scope = KnowledgeScope(id=1, scope_code="s2", scope_name="S2")
        topic = KnowledgeTopic(id=2, topic_code="t", topic_name="T", scope_code="old")
        session = _ScriptedSession([_Result(scalar=scope), _Result(scalar=topic)])
        assert await svc.bind_topic_to_scope(session, "s2", "t") is True
        assert topic.scope_code == "s2"
        assert session.commits == 1


class TestListTopics:
    async def test_filters_by_scope_when_given(self):
        session = _ScriptedSession([_Result(rows=[])])
        await svc.list_topics(session, scope_code="deploy")
        where = session.statements[0].upper().split("WHERE", 1)[1]
        assert "SCOPE_CODE" in where

    async def test_no_scope_filter_when_empty(self):
        """不传 scope_code 时不加 scope 过滤（等价于"列出全部主题"）"""
        session = _ScriptedSession([_Result(rows=[])])
        await svc.list_topics(session)
        # 只断言 WHERE 段：SELECT 列表里本来就有 scope_code 列
        where = session.statements[0].upper().split("WHERE", 1)[1]
        assert "SCOPE_CODE" not in where

    async def test_tenant_filter_applied(self):
        session = _ScriptedSession([_Result(rows=[])])
        await svc.list_topics(session, tenant_id="t1")
        assert "tenant_id" in session.statements[0]


class TestListTopicDocuments:
    def _doc(self, **kw: Any) -> Document:
        base = {"id": 10, "doc_id": "d1", "document_name": "手册", "file_type": 1}
        base.update(kw)
        return Document(**base)

    async def test_serializes_rows(self):
        rel = TopicDocumentRelation(
            id=1,
            topic_code="install",
            document_id=10,
            relation_score=Decimal("0.8500"),
            relation_source="manual",
            reason="人工绑定",
            status=BusinessStatus.YES.value,
        )
        doc = self._doc(knowledge_scope_code="deploy", business_category="操作手册")
        session = _ScriptedSession([_Result(rows=[(rel, doc)])])
        data = await svc.list_topic_documents(session, "install")
        assert len(data) == 1
        assert data[0]["doc_id"] == "d1"
        assert data[0]["title"] == "手册"
        assert data[0]["relation_score"] == "0.8500"
        assert data[0]["reason"] == "人工绑定"

    async def test_null_score_defaults_to_zero(self):
        rel = TopicDocumentRelation(id=1, topic_code="t", document_id=10, status=1)
        doc = self._doc()
        session = _ScriptedSession([_Result(rows=[(rel, doc)])])
        data = await svc.list_topic_documents(session, "t")
        assert data[0]["relation_score"] == "0.0000"

    async def test_missing_optional_fields_become_empty(self):
        rel = TopicDocumentRelation(id=1, topic_code="t", document_id=10, status=1)
        doc = self._doc()
        session = _ScriptedSession([_Result(rows=[(rel, doc)])])
        data = await svc.list_topic_documents(session, "t")
        assert data[0]["document_tags"] == ""

    async def test_tenant_filter_applied(self):
        session = _ScriptedSession([_Result(rows=[])])
        await svc.list_topic_documents(session, "t", tenant_id="t1")
        assert "tenant_id" in session.statements[0]


class TestSaveTopicDocument:
    async def test_raises_when_topic_or_doc_missing(self):
        session = _ScriptedSession([_Result(scalar=None), _Result(scalar=None)])
        with pytest.raises(ValueError, match="Topic or Document not found"):
            await svc.save_topic_document(session, "t", "d1")

    async def test_creates_relation(self):
        topic = KnowledgeTopic(id=1, topic_code="t", topic_name="T")
        doc = Document(id=10, doc_id="d1", document_name="手册", file_type=1)
        session = _ScriptedSession(
            [_Result(scalar=topic), _Result(scalar=doc), _Result(scalar=None)]
        )
        result = await svc.save_topic_document(
            session, "t", "d1", relation_score=0.7, relation_source="auto", reason="相似"
        )
        created = [o for o in session.added if isinstance(o, TopicDocumentRelation)]
        assert len(created) == 1
        assert created[0].relation_source == "auto"
        assert result["docId"] == "d1"
        assert result["relation_score"] == "0.7"

    async def test_updates_existing_relation(self):
        topic = KnowledgeTopic(id=1, topic_code="t", topic_name="T")
        doc = Document(id=10, doc_id="d1", document_name="手册", file_type=1)
        rel = TopicDocumentRelation(id=5, topic_code="t", document_id=10, status=1)
        session = _ScriptedSession(
            [_Result(scalar=topic), _Result(scalar=doc), _Result(scalar=rel)]
        )
        await svc.save_topic_document(session, "t", "d1", relation_score=0.33)
        assert rel.relation_score == Decimal("0.33")
        assert session.added == []


class TestRemoveTopicDocument:
    async def test_false_when_document_missing(self):
        session = _ScriptedSession([_Result(scalar=None)])
        assert await svc.remove_topic_document(session, "t", "nope") is False

    async def test_soft_deletes_relation(self):
        doc = Document(id=10, doc_id="d1", document_name="手册", file_type=1)
        session = _ScriptedSession([_Result(scalar=doc), _Result(rowcount=1)])
        assert await svc.remove_topic_document(session, "t", "d1") is True
        assert "update" in session.statements[1].lower()
        assert session.commits == 1

    async def test_reports_miss(self):
        doc = Document(id=10, doc_id="d1", document_name="手册", file_type=1)
        session = _ScriptedSession([_Result(scalar=doc), _Result(rowcount=0)])
        assert await svc.remove_topic_document(session, "t", "d1") is False
