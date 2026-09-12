"""Pipeline RAG Python — 配置包

Settings 聚合所有子域配置，通过 get_settings() 获取全局单例。
各子域 Settings 在 app/config/ 下按领域分文件存放。
"""

import logging
from functools import lru_cache

from app.config.app import AppSettings, PreviewModeSettings
from app.config.db import MySQLSettings, PostgresSettings
from app.config.infra import (
    ElasticsearchSettings,
    HealthSettings,
    MinIOSettings,
    Neo4jSettings,
    RedisSettings,
)
from app.config.jev import JEVSettings
from app.config.langfuse import LangfuseSettings
from app.config.llm import LLMSettings, RerankSettings, TavilySettings
from app.config.otel import OtelSettings
from app.config.pipeline import (
    AgentSettings,
    CelerySettings,
    ChatCacheSettings,
    ChunkSettings,
    FactMemorySettings,
    FeishuSettings,
    MemorySettings,
    MinerUSettings,
    RAGSettings,
    RateLimitSettings,
    RecommendationSettings,
    S3ConnectorSettings,
    StructureParsingSettings,
    WebConnectorSettings,
)
from app.config.security import JWTSettings, SecuritySettings
from app.observability.settings import ObservabilitySettings
from app.safety.config import CircuitBreakerSettings, SafetySettings

logger = logging.getLogger(__name__)


class Settings:
    """全局配置单例，通过 get_settings() 获取"""

    def __init__(self) -> None:
        self.app: AppSettings = AppSettings()
        self.mysql: MySQLSettings = MySQLSettings()
        self.postgres: PostgresSettings = PostgresSettings()
        self.redis: RedisSettings = RedisSettings()
        self.es: ElasticsearchSettings = ElasticsearchSettings()
        self.neo4j: Neo4jSettings = Neo4jSettings()
        self.minio: MinIOSettings = MinIOSettings()
        self.llm: LLMSettings = LLMSettings()
        self.tavily: TavilySettings = TavilySettings()
        self.rerank: RerankSettings = RerankSettings()
        self.jwt: JWTSettings = JWTSettings()
        self.security: SecuritySettings = SecuritySettings()
        self.celery: CelerySettings = CelerySettings()
        self.rag: RAGSettings = RAGSettings()
        self.fact_memory: FactMemorySettings = FactMemorySettings()
        self.agent: AgentSettings = AgentSettings()
        self.memory: MemorySettings = MemorySettings()
        self.mineru: MinerUSettings = MinerUSettings()
        self.s3_connector: S3ConnectorSettings = S3ConnectorSettings()
        self.feishu: FeishuSettings = FeishuSettings()
        self.chat_cache: ChatCacheSettings = ChatCacheSettings()
        self.web_connector: WebConnectorSettings = WebConnectorSettings()
        self.structure: StructureParsingSettings = StructureParsingSettings()
        self.preview: PreviewModeSettings = PreviewModeSettings()
        self.chunk: ChunkSettings = ChunkSettings()
        self.safety: SafetySettings = SafetySettings()
        self.circuit_breaker: CircuitBreakerSettings = CircuitBreakerSettings()
        self.recommendation: RecommendationSettings = RecommendationSettings()
        self.rate_limit: RateLimitSettings = RateLimitSettings()
        self.observability: ObservabilitySettings = ObservabilitySettings()
        self.langfuse: LangfuseSettings = LangfuseSettings()
        self.otel: OtelSettings = OtelSettings()
        self.jev: JEVSettings = JEVSettings()
        self.health: HealthSettings = HealthSettings()
        self._check_default_credentials()

    # 上架前必须替换的占位凭据。代码默认值已改为空串（见各子域 Settings），
    # 这里保留一份显式名单用于兼容"用户自己填了占位值"的场景。
    _KNOWN_DEFAULT_CREDENTIALS = {
        "elastic",
        "neo4j",
        "minioadmin",
        "pipeline-rag-admin-token-secret-change-me",
        "admin123456",
        "change-me-jwt-secret-key",
    }

    # 这些凭据必须非空才能启动：空值不会触发"像是默认值"的判断，
    # 但会让连接直接失败（更难排查）。启动期统一提示。
    _REQUIRED_CREDENTIALS = {
        "MySQL password": ("mysql", "password", "MYSQL_PASSWORD"),
        "Postgres password": ("postgres", "password", "POSTGRES_PASSWORD"),
    }

    def _check_default_credentials(self) -> None:
        checks = {
            "MySQL password": self.mysql.password,
            "Postgres password": self.postgres.password,
            "Elasticsearch password": self.es.password,
            "Neo4j password": self.neo4j.password,
            "MinIO access key": self.minio.access_key,
            "MinIO secret key": self.minio.secret_key,
            "JWT secret key": self.jwt.secret_key,
            "Admin password": self.jwt.admin_password,
        }
        weak_keys = []
        empty_keys = []
        for name, value in checks.items():
            if not (value or "").strip():
                empty_keys.append(name)
            elif value in self._KNOWN_DEFAULT_CREDENTIALS:
                weak_keys.append(name)

        for name in empty_keys:
            logger.warning("⚠️ %s is empty, set it via environment variable", name)
        for name in weak_keys:
            logger.warning(
                "⚠️ %s using default/placeholder value, production deployment must override via environment variable",
                name,
            )

        if self.app.env == "production" and weak_keys:
            raise ValueError(
                f"Production deployment cannot use default credentials for: {', '.join(weak_keys)}. "
                "Please configure strong credentials via environment variables."
            )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """返回全局唯一配置实例（lru_cache 保证单例）"""
    return Settings()
