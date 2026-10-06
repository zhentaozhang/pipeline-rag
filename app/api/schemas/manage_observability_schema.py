"""可观测性 / 运维看板 / 评估实验 / 图谱干预。

从 app/api/schemas/manage_schema.py 按端点域拆出：单文件 380 行承载文档/知识/观测
全域响应体，改一处要在 36 个类里找上下文。拆分是纯文件移动，无依赖变化。
"""

from pydantic import Field

from app.api.schemas.response import CamelModel

# ── 可观测性 VOs ─────────────────────────────────────────────────────────


class ChannelExecutionVO(CamelModel):
    sub_question: str = ""
    channel: str = ""
    recalled_count: int = 0
    accepted_count: int = 0


class RetrievalResultVO(CamelModel):
    sub_question: str = ""
    phase: str = ""
    chunk_id: str = ""
    score: float = 0.0
    rank: int = 0


class ExchangeTraceVO(CamelModel):
    conversation_id: str = ""
    exchange_id: int = 0
    channel_executions: list[ChannelExecutionVO] = Field(default_factory=list)
    retrieval_results: list[RetrievalResultVO] = Field(default_factory=list)


class RouteTraceItemVO(CamelModel):
    conversation_id: str = ""
    exchange_id: int | None = None
    question: str = ""
    rewrite_question: str = ""
    mode: str = ""
    confidence: float = 0.0
    route_status: str = ""
    created_at: str | None = None


class RouteTracePageResponse(CamelModel):
    records: list[RouteTraceItemVO] = Field(default_factory=list)
    total: int = 0
    page_no: int = 1
    page_size: int = 20
    total_pages: int = 0


# ── 运维看板 / 评估 / 图谱干预 请求体 ──────────────────────────────────────


class OverviewRequest(CamelModel):
    """运营总览无参数（保留空模型以维持前端既有 POST 调用）"""


class TrendRequest(CamelModel):
    days: int = 14


class RouteTracePageRequest(CamelModel):
    page_no: str | None = None
    page_size: str | None = None
    conversation_id: str | None = None
    mode: str | None = None
    route_status: str | None = None


class EvaluationDatasetPageRequest(CamelModel):
    page_no: int = 1
    page_size: int = 20


class EvaluationRunRequest(CamelModel):
    dataset_ids: list[int] | None = None


class EvaluationDeleteRequest(CamelModel):
    dataset_id: int


class ExperimentRunRequest(CamelModel):
    dataset_name: str = "rag-golden"
    run_name: str | None = None


class GraphBlacklistRequest(CamelModel):
    """图谱黑名单请求"""

    source_node: str
    target_node: str
    action: str = "block"
