"""Redis、Elasticsearch、Neo4j、MinIO、健康检查等基础设施配置。"""

from pydantic import computed_field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.config.base import _ENV_FILE


class RedisSettings(BaseSettings):
    """Redis 配置（缓存 + 分布式锁 + Celery Broker）"""

    host: str = "localhost"
    port: int = 6379
    db: int = 0
    password: str = ""
    max_connections: int = 100
    lease_ttl_seconds: int = 30
    renew_interval_seconds: int = 10

    @computed_field
    @property
    def url(self) -> str:
        auth = f":{self.password}@" if self.password else ""
        return f"redis://{auth}{self.host}:{self.port}/{self.db}"

    model_config = SettingsConfigDict(env_prefix="REDIS_", env_file=_ENV_FILE, extra="ignore")


class ElasticsearchSettings(BaseSettings):
    """Elasticsearch 配置"""

    enabled: bool = True
    host: str = "localhost"
    port: int = 9200
    scheme: str = "http"
    user: str = "elastic"
    password: str = "elastic"
    index_prefix: str = "pipeline_rag"
    # B1-4：三个索引名改为"显式配置优先、留空按 index_prefix 派生"。
    # 派生结果必须与接线前代码里的真实索引名一致，否则上线即查不到数据：
    #   chunk → {prefix}_document_chunk（原 app/infra/es.py 自己拼前缀）
    #   nav   → {prefix}_navigation_index（原硬编码 pipeline_rag_navigation_index）
    #   route → {prefix}_knowledge_route（原 app/infra/route_indexer.py 自己拼前缀）
    keyword_index_name: str = ""
    navigation_index_name: str = ""
    route_index_name: str = ""
    analyzer: str = "ik_max_word"
    search_analyzer: str = "ik_smart"
    connect_timeout_ms: int = 3000
    socket_timeout_ms: int = 5000
    max_retries: int = 3

    @computed_field
    @property
    def base_url(self) -> str:
        return f"{self.scheme}://{self.host}:{self.port}"

    @model_validator(mode="after")
    def _derive_index_names(self) -> "ElasticsearchSettings":
        if not self.keyword_index_name:
            self.keyword_index_name = f"{self.index_prefix}_document_chunk"
        if not self.navigation_index_name:
            self.navigation_index_name = f"{self.index_prefix}_navigation_index"
        if not self.route_index_name:
            self.route_index_name = f"{self.index_prefix}_knowledge_route"
        return self

    model_config = SettingsConfigDict(env_prefix="ES_", env_file=_ENV_FILE, extra="ignore")


class Neo4jSettings(BaseSettings):
    """Neo4j 配置（文档结构图谱）"""

    enabled: bool = False
    uri: str = "bolt://localhost:7687"
    user: str = "neo4j"
    password: str = "neo4j"
    database: str = "neo4j"
    query_timeout_seconds: int = 5

    model_config = SettingsConfigDict(env_prefix="NEO4J_", env_file=_ENV_FILE, extra="ignore")


class MinIOSettings(BaseSettings):
    """MinIO 对象存储配置"""

    endpoint: str = "localhost:9000"
    access_key: str = "minioadmin"
    secret_key: str = "minioadmin"
    bucket: str = "pipeline-rag-document"
    secure: bool = False
    object_prefix: str = "rag/document"
    parsed_text_prefix: str = "rag/parsed-text"

    model_config = SettingsConfigDict(env_prefix="MINIO_", env_file=_ENV_FILE, extra="ignore")


class HealthSettings(BaseSettings):
    """健康检查探测配置"""

    # 单次下游探测超时（秒）：/health 聚合探测里每一项的 asyncio.wait_for 上限，
    # 防止某个依赖连接挂死拖垮整个 healthcheck（K8s probe 会因此超时判定失败）。
    probe_timeout_seconds: float = 3.0

    model_config = SettingsConfigDict(env_prefix="HEALTH_", env_file=_ENV_FILE, extra="ignore")
