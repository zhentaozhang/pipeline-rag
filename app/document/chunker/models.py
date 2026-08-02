"""分块策略枚举与 Chunk 数据结构。"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class ChunkStrategyType(StrEnum):
    STRUCTURE = "structure"
    RECURSIVE = "recursive"
    SEMANTIC = "semantic"
    LLM = "llm"


@dataclass
class Chunk:
    chunk_id: str
    doc_id: str
    content: str
    chunk_index: int
    chunk_type: str = "child"
    parent_chunk_id: str | None = None
    section_title: str | None = None
    token_count: int = 0
    canonical_path: str | None = None
    section_path: str | None = None
    structure_node_id: int | None = None
    structure_node_type: int | None = None
    item_index: int = 0
    document_id: int = 0
    plan_id: int | None = None
    # P0-1 真 Contextual Retrieval：LLM 生成的 chunk 文档内上下文（仅检索用，不改变正文存储）
    contextual_context: str = ""
    # 多租户/知识域归属。切块阶段拿不到这些值（chunker 只处理文本），由向量化
    # 任务在拿到 Document 行后回填，下游 vectorizer/indexer 再用 `getattr(chunk, ...)`
    # 读取。此前靠运行期 `chunk.tenant_id = ...` 动态挂属性，dataclass 上没有声明，
    # 于是 vectorizer 侧只能写 `getattr(chunk, "tenant_id", "default")` 且赋值处需要
    # `# type: ignore[attr-defined]` —— 字段拼错既不会被 mypy 抓到也不会报错，
    # 只会静默退回默认值。声明出来即消除这一类隐患。
    tenant_id: str = "default"
    scope_code: str = ""
    business_category: str = ""
    document_tags: str = ""
