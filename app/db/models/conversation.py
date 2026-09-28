"""会话、轮次、记忆与飞书绑定等对话域表模型。"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.models.base import TimestampMixin
from app.db.session import Base


class ConversationSession(Base, TimestampMixin):
    """会话表（对应 conversation_session）"""

    __tablename__ = "conversation_session"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    tenant_id: Mapped[str] = mapped_column(
        String(64), default="default", server_default="default", nullable=False, index=True
    )
    conversation_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    user_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    title: Mapped[str] = mapped_column(String(256), nullable=True)
    chat_mode: Mapped[str] = mapped_column(String(32), default="auto")
    memory_strategy: Mapped[str] = mapped_column(String(32), default="summary_compression")
    is_deleted: Mapped[bool] = mapped_column(Boolean, default=False)
    is_pinned: Mapped[bool] = mapped_column(Boolean, default=False)
    pinned_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    status: Mapped[int | None] = mapped_column(Integer, default=1, nullable=True)

    # 与 0005_tenant_indexes 迁移保持一致：会话列表按 (租户, 用户, 更新时间倒序) 过滤。
    __table_args__ = (
        Index(
            "ix_conversation_session_tenant_user_updated",
            "tenant_id",
            "user_id",
            "updated_at",
        ),
    )


class ChatDialogue(Base, TimestampMixin):
    """对话记录（table=pipeline_rag_chat_dialogue）"""

    __tablename__ = "pipeline_rag_chat_dialogue"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    conversation_id: Mapped[str] = mapped_column(
        "dialogue_code", String(64), nullable=False, index=True
    )
    session_status: Mapped[int | None] = mapped_column("dialogue_stage", Integer, nullable=True)
    chat_mode: Mapped[int | None] = mapped_column(Integer, nullable=True)
    selected_document_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    selected_document_name: Mapped[str | None] = mapped_column(String(256), nullable=True)
    status: Mapped[int | None] = mapped_column(Integer, default=1, nullable=True)


class ConversationExchange(Base, TimestampMixin):
    """单轮对话记录（table=pipeline_rag_chat_exchange）"""

    __tablename__ = "pipeline_rag_chat_exchange"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    conversation_id: Mapped[str] = mapped_column(
        "dialogue_code", String(64), nullable=False, index=True
    )
    question: Mapped[str] = mapped_column("user_prompt", Text, nullable=False)
    answer: Mapped[str] = mapped_column("reply_content", Text, nullable=True)
    thinking_steps: Mapped[str | None] = mapped_column("reasoning_note_list", Text, nullable=True)
    references: Mapped[str | None] = mapped_column("source_snapshot_list", Text, nullable=True)
    recommendations: Mapped[str | None] = mapped_column(
        "followup_suggestion_list", Text, nullable=True
    )
    used_tools: Mapped[str | None] = mapped_column("tool_trace_list", Text, nullable=True)
    debug_trace_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    tokens_used: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    execution_mode: Mapped[str | None] = mapped_column(String(32), nullable=True)
    turn_status: Mapped[int | None] = mapped_column("exchange_state", Integer, nullable=True)
    error_message: Mapped[str | None] = mapped_column("finish_note", Text, nullable=True)
    first_response_time_ms: Mapped[int | None] = mapped_column(
        "first_token_latency_ms", BigInteger, nullable=True
    )
    total_response_time_ms: Mapped[int | None] = mapped_column(
        "total_latency_ms", BigInteger, nullable=True
    )
    status: Mapped[int | None] = mapped_column(Integer, default=1, nullable=True)


class ConversationMemory(Base, TimestampMixin):
    """会话记忆（table=pipeline_rag_chat_memory_summary）"""

    __tablename__ = "pipeline_rag_chat_memory_summary"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    conversation_id: Mapped[str] = mapped_column(
        "dialogue_code", String(64), nullable=False, unique=True, index=True
    )
    covered_exchange_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    covered_exchange_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    compression_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    summary_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    summary_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    summary_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_source_edit_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    status: Mapped[int | None] = mapped_column(Integer, default=1, nullable=True)


class ConversationSummarySnapshot(Base, TimestampMixin):
    """摘要快照（append-only）：每次压缩追加一版，指针表只镜像最新一版。"""

    __tablename__ = "pipeline_rag_chat_summary_snapshot"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    conversation_id: Mapped[str] = mapped_column(
        "dialogue_code", String(64), nullable=False, index=True
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    covered_exchange_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    covered_exchange_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    summary_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    summary_json: Mapped[str | None] = mapped_column(Text, nullable=True)


class FeishuBinding(Base):
    """飞书 IM 会话 ↔ 平台会话映射（P3-4）：(chat_id, open_id) 维度独立上下文"""

    __tablename__ = "feishu_binding"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    chat_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    open_id: Mapped[str] = mapped_column(String(64), nullable=False)
    conversation_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=func.now(), onupdate=func.now(), nullable=False
    )

    __table_args__ = (UniqueConstraint("chat_id", "open_id", name="uk_feishu_binding_chat_open"),)
