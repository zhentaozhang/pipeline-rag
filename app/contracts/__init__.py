"""跨域 DTO 契约。

归属规则（新增 DTO 时按这条判断，不要两头放）::

    跨层复用（≥2 个包读写，或由 service 构造后交给 api 序列化）  → app/contracts/
    只描述 HTTP 报文（请求体 / 响应体，且不进 service）          → app/api/schemas/
    某个包内部的中间结构（只在包内传递、不跨层）                  → 留在该包，且不叫 *Schema

接口一律从 app.contracts 导入；base 只放基类（CamelModel），不承载业务字段。

后缀规则（按"它在协议里的角色"选，不以所在目录为准）::

    *Request      HTTP 请求体，只进 api 层                    → app/api/schemas/
    *Response     HTTP 响应体，只进 api 层                    → app/api/schemas/
    *VO           给前端看的视图对象（含 api 与 contracts 两处）
    *Result       函数/方法的返回值（含 ORM 查询的行结果）
    *Settings     pydantic-settings 配置类，env 前缀唯一       → app/config/ 或域内 settings.py
    *Config       dataclass 参数包（跨模块传递的一组开关，不读环境变量）
    *Port         Protocol 接口（实现者至少两个，否则不抽）
    裸名词        领域实体（Document / Evidence / Conversation 之类）

不叫 *Schema（那是"没想清楚归属"的代号，历史上已清零），也不新造 *DTO / *Bean。
"""

from app.contracts.base import CamelModel
from app.contracts.conversation import (
    AnswerHistoryContext,
    ClarificationQA,
    ClarificationQuestion,
    ConversationSessionVO,
    ExecutionPlan,
    HistoryPlanningContext,
    SessionDetailVO,
    SessionPageResponse,
    StreamLaunchPlan,
    SubPlan,
)
from app.contracts.execution import (
    ConversationSessionListVo,
    ConversationStopVo,
    DocumentUploadVo,
    PromptAssemblyResult,
    WorkerResult,
)
from app.contracts.history import (
    ConversationSummaryPayload,
    HistoryTurn,
    MemoryContext,
)
from app.contracts.navigation import (
    DocumentNavigationDecision,
    ItemAnchor,
    StructureAnchor,
)
from app.contracts.retrieval import (
    Evidence,
    SearchReference,
    SubQuestion,
    SubQuestionEvidence,
)
from app.contracts.trace import ChatDebugTrace, ChatLimitStats, ChatModelUsageTrace

__all__ = [
    "AnswerHistoryContext",
    "CamelModel",
    "ChatDebugTrace",
    "ChatLimitStats",
    "ChatModelUsageTrace",
    "ClarificationQA",
    "ClarificationQuestion",
    "ConversationSessionListVo",
    "ConversationSessionVO",
    "ConversationStopVo",
    "ConversationSummaryPayload",
    "DocumentNavigationDecision",
    "DocumentUploadVo",
    "Evidence",
    "ExecutionPlan",
    "HistoryPlanningContext",
    "HistoryTurn",
    "ItemAnchor",
    "MemoryContext",
    "PromptAssemblyResult",
    "SearchReference",
    "SessionDetailVO",
    "SessionPageResponse",
    "StreamLaunchPlan",
    "StructureAnchor",
    "SubPlan",
    "SubQuestion",
    "SubQuestionEvidence",
    "WorkerResult",
]
