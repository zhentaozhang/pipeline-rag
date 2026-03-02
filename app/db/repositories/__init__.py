"""数据访问层（仓储）。

约定：`app/api/**` 不得直接 import `app.db.models`（见 pyproject 的
`[tool.ruff.lint.flake8-tidy-imports.banned-api]`）。端点需要什么查询，就到这里加方法，
把 SQLAlchemy 的 `select(...)`/模型类型留在本包内，端点只拿到结果对象或普通数据。
"""

from app.db.repositories.auth_repository import AuthRepository
from app.db.repositories.conversation_repository import ConversationRepository
from app.db.repositories.document_repository import DocumentRepository
from app.db.repositories.knowledge_repository import KnowledgeRepository
from app.db.repositories.observability_repository import ObservabilityRepository
from app.db.repositories.routing_repository import RoutingRepository
from app.db.repositories.trace_repository import TraceRepository

__all__ = [
    "AuthRepository",
    "ConversationRepository",
    "DocumentRepository",
    "KnowledgeRepository",
    "ObservabilityRepository",
    "RoutingRepository",
    "TraceRepository",
]
