"""MySQL 与 PostgreSQL 连接配置。"""

from pydantic import computed_field
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.config.base import _ENV_FILE


class MySQLSettings(BaseSettings):
    """MySQL 配置（业务数据库）"""

    host: str = "localhost"
    port: int = 3306
    db: str = "pipeline_rag"
    user: str = "root"
    # 空串表示未配置（见 app/config/selfcheck.py 启动自检）。
    # 历史默认值是某个真实开发机口令 "5656"，照抄即可连上别人的库。
    password: str = ""
    pool_size: int = 20
    max_overflow: int = 40
    slow_query_ms: int = 500  # 第三轮 #6：慢查询告警阈值（db 事件监听）

    @computed_field
    @property
    def url(self) -> str:
        return f"mysql+aiomysql://{self.user}:{self.password}@{self.host}:{self.port}/{self.db}"

    @computed_field
    @property
    def sync_url(self) -> str:
        return f"mysql+pymysql://{self.user}:{self.password}@{self.host}:{self.port}/{self.db}"

    model_config = SettingsConfigDict(env_prefix="MYSQL_", env_file=_ENV_FILE, extra="ignore")


class PostgresSettings(BaseSettings):
    """PostgreSQL + PGVector 配置"""

    hnsw_index_enabled: bool = True  # 第三轮 #1：embedding 列 HNSW 向量索引（防全表扫描）
    # 第四轮 #2：JSONB 元数据过滤表达式索引（防逐行解 JSON 全表扫）。
    # 检索通道按 metadata_json->>'scope_code'/'status'/'doc_type'/'businessCategory'
    # 等值过滤、documentName ILIKE '%x%' 模糊过滤；无索引时数据量增长后线性退化。
    jsonb_index_enabled: bool = True

    enabled: bool = True
    host: str = "localhost"
    port: int = 5432
    db: str = "pipeline_rag_vector"
    user: str = "postgres"
    # 空串表示未配置（启动自检会拦）。
    password: str = ""
    asyncpg_min_size: int = 5
    asyncpg_max_size: int = 25
    sqlalchemy_pool_size: int = 10
    sqlalchemy_max_overflow: int = 20

    @computed_field
    @property
    def url(self) -> str:
        return f"postgresql+asyncpg://{self.user}:{self.password}@{self.host}:{self.port}/{self.db}"

    @computed_field
    @property
    def sync_url(self) -> str:
        return (
            f"postgresql+psycopg2://{self.user}:{self.password}@{self.host}:{self.port}/{self.db}"
        )

    model_config = SettingsConfigDict(env_prefix="POSTGRES_", env_file=_ENV_FILE, extra="ignore")
