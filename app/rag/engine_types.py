"""RAG 检索引擎的数据类型（从 engine.py 拆出）。

把 `RagRetrievalContext` 与 `RetrievalChannelResult` 独立成模块，供
`RagRetrievalEngine`（app/rag/engine.py）与 `EvidenceGateMixin`
（app/rag/engine_gates.py）共享，避免两者互引形成循环 import。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from app.contracts import Evidence, SubQuestionEvidence


@dataclass
class RagRetrievalContext:
    """RAG 检索上下文：保存各子问题的检索结果"""

    retrieval_question: str = ""
    sub_question_evidence_list: list[SubQuestionEvidence] = field(default_factory=list)
    retrieval_notes: list[str] = field(default_factory=list)
    used_channels: set[str] = field(default_factory=set)

    @property
    def is_empty(self) -> bool:
        return not self.sub_question_evidence_list or all(
            not se.evidences for se in self.sub_question_evidence_list
        )

    @property
    def has_retrieval_failure(self) -> bool:
        """是否存在检索故障（超时/异常）——区别于"检索正常但零命中"。"""
        return any(se.is_failed for se in self.sub_question_evidence_list)


@dataclass
class RetrievalChannelResult:
    """单个检索通道的结果"""

    channel_name: str
    documents: list[Evidence] = field(default_factory=list)
    duration_ms: int = 0
    error_message: str = ""
    recalled_count: int = 0
    accepted_count: int = 0
    avg_score: float = 0.0
