"""检索 DTO — 子问题、证据与引用条目。"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


class SubQuestion(BaseModel):
    """子问题（Orchestrator 拆分后的最小检索单元）"""

    index: int
    text: str  # 改写/补全后的子问题文本
    original: str = ""  # 原始问题（拆分前）
    tenant_id: str = "default"  # 租户ID隔离
    scope_code: str | None = None  # 关联知识域
    doc_ids: list[str] = Field(default_factory=list)  # 路由锁定的文档
    # 额外节级多维过滤参数
    structure_node_id: int | None = None
    section_path: str | None = None
    canonical_path: str | None = None
    item_index: int | None = None
    # 文档级过滤提示
    document_name_hints: list[str] = Field(default_factory=list)
    business_category_hints: list[str] = Field(default_factory=list)
    document_tag_hints: list[str] = Field(default_factory=list)
    # 文档生命周期与类型过滤
    include_deprecated: bool | None = None
    doc_type: str | None = None
    status_filter: str | None = None
    # 查询增强字段
    retrieval_query: str = ""
    query_context_hints: list[str] = Field(default_factory=list)
    keywords: list[str] = Field(default_factory=list)


class Evidence(BaseModel):
    """单条检索证据（chunk 粒度）"""

    chunk_id: str
    doc_id: str
    title: str
    content: str
    source_type: str = "document"  # document | web
    score: float = 0.0  # 融合后最终得分
    reference_id: int | None = None  # [1][2] 引用编号，由 ReferenceMapper 分配
    url: str | None = None  # 网页引用时的 URL
    # 文档层级元数据：title 是兼容旧消费方的展示名（历史上塞的是章节路径），
    # 需要"文档名 / 章节路径 / 叶子章节标题"的地方应读下面三个显式字段。
    section_title: str | None = None
    section_path: str = ""
    document_name: str = ""

    # 溯源与打分 Metadata
    original_score: float = 0.0
    rrf_score: float = 0.0
    rerank_score: float = 0.0
    channel: str = ""  # vector | keyword | hybrid
    chunk_no: int | None = None
    parent_block_id: int | None = None

    # Child Chunk 溯源与高亮对齐
    child_chunk_id: str | None = None
    child_chunk_text: str | None = None

    # Rerank 元数据
    rerank_model: str | None = None
    rerank_query: str | None = None
    rerank_duration_ms: int | None = None
    rerank_original_index: int | None = None

    # Gate & Final Selection 诊断信息
    gate_passed: bool = True
    is_selected: bool = False
    final_rank: int | None = None
    selection_reason: str = ""


class SubQuestionEvidence(BaseModel):
    """单个子问题对应的证据集合"""

    sub_question: SubQuestion
    evidences: list[Evidence] = Field(default_factory=list)
    channel_trace: dict[str, Any] = Field(default_factory=dict)  # 检索通道诊断信息
    fused_candidate_count: int | None = None  # 融合后候选数
    parent_candidate_count: int | None = None  # 父块提升后候选数
    reranked_candidate_count: int | None = None  # 重排后候选数
    # P0-12：检索结论。ok=正常（含"两通道都正常返回但确实没召回"的零命中）；
    # timeout/error=检索故障，下游不得表述成"知识库没资料"；gated=召回了但全被闸门过滤。
    # 默认 ok，保证不传该字段的旧构造语义不变。
    status: Literal["ok", "timeout", "error", "gated"] = "ok"
    error: str | None = None  # 故障明细，仅 timeout/error 时有值

    @property
    def is_failed(self) -> bool:
        """检索故障（超时/异常），区别于"检索正常但零命中"。"""
        return self.status in ("timeout", "error")


class SearchReference(BaseModel):
    """引用去重条目"""

    reference_id: str = ""
    source_type: str = "document"
    title: str = ""
    url: str | None = None
    snippet: str = ""
    document_id: int | None = None
    document_name: str = ""
    chunk_id: int | None = None
    parent_block_id: int | None = None
    parent_block_no: int | None = None
    chunk_no: int | None = None
    child_chunk_id: str | None = None
    child_chunk_text: str | None = None
    section_path: str = ""
    structure_node_id: int | None = None
    structure_node_type: int | None = None
    canonical_path: str = ""
    item_index: int | None = None
    score: float = 0.0
    sub_question_index: int | None = None
    sub_question: str = ""
    channel: str = ""
    tool_name: str = ""
    knowledge_scope_code: str = ""
    knowledge_scope_name: str = ""

    def unique_key(self) -> str:
        """去重键：parentBlockId > chunkId > url > sourceType+title+snippet"""
        if self.parent_block_id is not None:
            return f"PARENT:{self.parent_block_id}"
        if self.chunk_id is not None:
            return f"DOCUMENT:{self.chunk_id}"
        if self.url:
            return f"WEB:{self.url}"
        return f"{self.source_type}:{self.title}:{self.snippet}"
