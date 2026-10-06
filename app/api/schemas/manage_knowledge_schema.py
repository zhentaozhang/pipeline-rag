"""知识域 / 主题 / 主题-文档关联 VOs。

从 app/api/schemas/manage_schema.py 按端点域拆出：单文件 380 行承载文档/知识/观测
全域响应体，改一处要在 36 个类里找上下文。拆分是纯文件移动，无依赖变化。
"""

from pydantic import Field

from app.api.schemas.response import CamelModel

# ── 知识域/主题 VOs ──────────────────────────────────────────────────────


class KnowledgeScopeVO(CamelModel):
    """知识域视图对象"""

    scope_code: str
    scope_name: str
    description: str | None = None
    parent_scope_code: str | None = None
    sort_order: int | None = None
    aliases: str | None = None
    examples: str | None = None


class KnowledgeScopeSaveRequest(CamelModel):
    """知识域保存请求（完整字段对齐）"""

    scope_code: str
    scope_name: str
    description: str = ""
    parent_scope_code: str | None = None
    aliases: str | None = None
    examples: str | None = None
    sort_order: str | None = None


class KnowledgeTopicVO(CamelModel):
    """知识主题视图对象"""

    topic_code: str
    topic_name: str
    scope_code: str | None = None
    description: str | None = None
    aliases: str | None = None
    examples: str | None = None
    answer_shape: str | None = None
    execution_preference: str | None = None
    sort_order: int | None = None


class KnowledgeTopicSaveRequest(CamelModel):
    """知识主题保存请求（完整字段对齐）"""

    scope_code: str
    topic_code: str
    topic_name: str
    description: str | None = None
    aliases: str | None = None
    examples: str | None = None
    answer_shape: str | None = None
    execution_preference: str | None = None
    sort_order: str | None = None


# ── 主题文档关联 VOs ─────────────────────────────────────────────────────


class TopicDocumentVO(CamelModel):
    """知识主题文档关联视图对象"""

    topic_code: str | None = None
    document_id: str | None = None
    doc_id: str | None = None
    title: str | None = None
    document_name: str | None = None
    relation_score: float | None = None
    relation_source: str | None = None
    reason: str | None = None
    knowledge_scope_code: str | None = None
    knowledge_scope_name: str | None = None
    business_category: str | None = None
    document_tags: str | None = None


class TopicDocumentSaveRequest(CamelModel):
    """主题-文档关系保存"""

    topic_code: str = Field(..., alias="topicCode")
    document_id: str = Field(..., alias="documentId")
    relation_score: float = Field(default=1.0, alias="relationScore")
    relation_source: str = Field(default="manual", alias="relationSource")
    reason: str = Field(default="", alias="reason")
    operator_id: str | None = Field(default=None, alias="operatorId")
