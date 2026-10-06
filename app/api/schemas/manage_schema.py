"""管理端接口 schema 的聚合入口（按端点域拆分后的兼容 re-export）。

历史是单文件 380 行、36 个类，文档/知识域/观测/评测全挤在一起。现在按端点域拆成：

    manage_document_schema.py      文档、策略、画像、切片、任务日志
    manage_knowledge_schema.py     知识域 / 主题 / 主题-文档关联
    manage_observability_schema.py 可观测性、运维看板、评估实验、图谱干预

本模块保留同名 re-export，历史 `from app.api.schemas.manage_schema import X` 不必改动；
新代码请直接从对应域模块导入。
"""

from app.api.schemas.manage_document_schema import (
    DocumentChunkDetailVO,
    DocumentChunkPageResponse,
    DocumentChunkVO,
    DocumentPageRequest,
    DocumentPageResponse,
    DocumentProfileVO,
    DocumentVO,
    ParentBlockVO,
    ProfileBatchRegenerateRequest,
    StrategyConfirmRequest,
    StrategyPipelineVO,
    StrategyPlanResponse,
    StrategyPlanStepVO,
    StrategyPlanVO,
    TaskLogVO,
)
from app.api.schemas.manage_knowledge_schema import (
    KnowledgeScopeSaveRequest,
    KnowledgeScopeVO,
    KnowledgeTopicSaveRequest,
    KnowledgeTopicVO,
    TopicDocumentSaveRequest,
    TopicDocumentVO,
)
from app.api.schemas.manage_observability_schema import (
    ChannelExecutionVO,
    EvaluationDatasetPageRequest,
    EvaluationDeleteRequest,
    EvaluationRunRequest,
    ExchangeTraceVO,
    ExperimentRunRequest,
    GraphBlacklistRequest,
    OverviewRequest,
    RetrievalResultVO,
    RouteTraceItemVO,
    RouteTracePageRequest,
    RouteTracePageResponse,
    TrendRequest,
)

__all__ = [
    # 文档
    "DocumentChunkDetailVO",
    "DocumentChunkPageResponse",
    "DocumentChunkVO",
    "DocumentPageRequest",
    "DocumentPageResponse",
    "DocumentProfileVO",
    "DocumentVO",
    "ParentBlockVO",
    "ProfileBatchRegenerateRequest",
    "StrategyConfirmRequest",
    "StrategyPipelineVO",
    "StrategyPlanResponse",
    "StrategyPlanStepVO",
    "StrategyPlanVO",
    "TaskLogVO",
    # 知识域
    "KnowledgeScopeSaveRequest",
    "KnowledgeScopeVO",
    "KnowledgeTopicSaveRequest",
    "KnowledgeTopicVO",
    "TopicDocumentSaveRequest",
    "TopicDocumentVO",
    # 观测 / 评估 / 图谱
    "ChannelExecutionVO",
    "EvaluationDatasetPageRequest",
    "EvaluationDeleteRequest",
    "EvaluationRunRequest",
    "ExchangeTraceVO",
    "ExperimentRunRequest",
    "GraphBlacklistRequest",
    "OverviewRequest",
    "RetrievalResultVO",
    "RouteTraceItemVO",
    "RouteTracePageRequest",
    "RouteTracePageResponse",
    "TrendRequest",
]
