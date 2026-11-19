"""Owner-scoped conversations, turn admissions and tool approvals."""

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Column,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    false,
    text,
)
from sqlalchemy.dialects.mysql import MEDIUMTEXT

from backend.core.time_service import now_utc
from backend.models.database import Base
from backend.models.time_types import UTCDateTime


class ChatConversation(Base):
    __tablename__ = "chat_conversations"
    __table_args__ = (
        Index("ix_chat_conversations_owner_updated", "owner_id", "updated_at"),
    )

    id = Column(String(36), primary_key=True)
    owner_id = Column(
        Integer, ForeignKey("telegram_users.id", ondelete="CASCADE"), nullable=False
    )
    title = Column(String(160), nullable=False)
    repository = Column(String(201), nullable=True)
    repository_id = Column(String(24), nullable=True)
    archived_at = Column(UTCDateTime, nullable=True)
    deleted_at = Column(UTCDateTime, nullable=True)
    active_turn_id = Column(String(36), nullable=True)
    active_until = Column(UTCDateTime, nullable=True)
    mcp_reads_enabled = Column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    memory_suggestions_enabled = Column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    memory_consent_version = Column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    created_at = Column(UTCDateTime, default=now_utc, nullable=False)
    updated_at = Column(UTCDateTime, default=now_utc, nullable=False)


class ChatTurn(Base):
    __tablename__ = "chat_turns"
    __table_args__ = (
        UniqueConstraint("conversation_id", "request_id"),
        Index(
            "ix_chat_turns_conversation_created", "conversation_id", "created_at", "id"
        ),
        Index("ix_chat_turns_memory_pending", "memory_status", "memory_ready_at", "id"),
    )

    id = Column(String(36), primary_key=True)
    conversation_id = Column(
        ForeignKey("chat_conversations.id", ondelete="CASCADE"), nullable=False
    )
    request_id = Column(String(36), nullable=False)
    request_digest = Column(String(64), nullable=False)
    approval_mode = Column(
        String(8), nullable=False, default="ask", server_default="ask"
    )
    codex_image_digest = Column(String(326), nullable=True)
    codex_workspace_key = Column(String(128), nullable=True)
    runtime_pin = Column(JSON(none_as_null=True), nullable=True)
    runtime_model_option_id = Column(String(64), nullable=True)
    runtime_workspace_key = Column(String(128), nullable=True)
    runtime_session_id = Column(String(128), nullable=True)
    message = Column(Text, nullable=False)
    image = Column(Text().with_variant(MEDIUMTEXT, "mysql"), nullable=True)
    image_mime_type = Column(String(40), nullable=True)
    answer = Column(
        Text().with_variant(MEDIUMTEXT, "mysql"), nullable=False, default=""
    )
    status = Column(String(20), nullable=False)
    error_code = Column(String(80), nullable=True)
    tool_events = Column(JSON, nullable=False, default=list)
    created_at = Column(UTCDateTime, default=now_utc, nullable=False)
    finished_at = Column(UTCDateTime, nullable=True)
    memory_consent_version = Column(Integer, nullable=True)
    memory_status = Column(String(16), nullable=True)
    memory_ready_at = Column(UTCDateTime, nullable=True)
    memory_attempts = Column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    memory_claim_token = Column(String(36), nullable=True)
    memory_error_code = Column(String(40), nullable=True)


class ChatFollowup(Base):
    __tablename__ = "chat_followups"
    __table_args__ = (
        UniqueConstraint("conversation_id", "request_id"),
        UniqueConstraint("conversation_id", "position"),
        Index("ix_chat_followups_pending", "conversation_id", "state", "position"),
    )

    id = Column(String(36), primary_key=True)
    conversation_id = Column(
        String(36),
        ForeignKey("chat_conversations.id", ondelete="CASCADE"),
        nullable=False,
    )
    request_id = Column(String(36), nullable=False)
    position = Column(BigInteger, nullable=False)
    intent_digest = Column(String(64), nullable=False)
    message = Column(Text, nullable=False)
    delivery = Column(String(8), nullable=False)
    state = Column(String(10), nullable=False, default="pending")
    turn_id = Column(
        String(36), ForeignKey("chat_turns.id", ondelete="SET NULL"), nullable=True
    )
    model_option_id = Column(String(64), nullable=True)
    reasoning_effort = Column(String(8), nullable=True)
    runtime_backend = Column(
        String(32), nullable=False, default="pi", server_default="pi"
    )
    approval_mode = Column(
        String(8), nullable=False, default="ask", server_default="ask"
    )
    created_at = Column(UTCDateTime, default=now_utc, nullable=False)


class UserMemory(Base):
    """A private memory explicitly captured from one owned user message."""

    __tablename__ = "user_memories"
    __table_args__ = (
        UniqueConstraint("owner_id", "scope_key", "fingerprint"),
        Index("ix_user_memories_scope_status", "owner_id", "scope_key", "status"),
        Index("ix_user_memories_source_conversation", "source_conversation_id"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    owner_id = Column(
        Integer, ForeignKey("telegram_users.id", ondelete="CASCADE"), nullable=False
    )
    scope_key = Column(String(40), nullable=False)
    source_conversation_id = Column(
        String(36),
        ForeignKey("chat_conversations.id", ondelete="CASCADE"),
        nullable=False,
    )
    source_turn_id = Column(
        String(36), ForeignKey("chat_turns.id", ondelete="CASCADE"), nullable=False
    )
    source_digest = Column(String(64), nullable=False)
    fingerprint = Column(String(64), nullable=False)
    evidence = Column(Text, nullable=False)
    origin = Column(
        String(16), nullable=False, default="manual", server_default="manual"
    )
    content = Column(Text, nullable=False)
    status = Column(String(16), nullable=False)
    version = Column(Integer, nullable=False)
    created_at = Column(UTCDateTime, nullable=False, default=now_utc)
    updated_at = Column(UTCDateTime, nullable=False, default=now_utc)
    expires_at = Column(UTCDateTime, nullable=True)


class UserMemoryRevision(Base):
    """Append-only decisions use digests so only the active record holds text."""

    __tablename__ = "user_memory_revisions"

    memory_id = Column(
        ForeignKey("user_memories.id", ondelete="CASCADE"), primary_key=True
    )
    version = Column(Integer, primary_key=True)
    actor_user_id = Column(Integer, nullable=False)
    content_digest = Column(String(64), nullable=False)
    status = Column(String(16), nullable=False)
    created_at = Column(UTCDateTime, nullable=False, default=now_utc)
    expires_at = Column(UTCDateTime, nullable=True)


class UserMemoryMerge(Base):
    """Links the two existing digest-only revisions of an owner decision."""

    __tablename__ = "user_memory_merges"
    __table_args__ = (
        ForeignKeyConstraint(
            ["retained_id", "retained_version"],
            ["user_memory_revisions.memory_id", "user_memory_revisions.version"],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["retired_id", "retired_version"],
            ["user_memory_revisions.memory_id", "user_memory_revisions.version"],
            ondelete="CASCADE",
        ),
    )

    retained_id = Column(Integer, primary_key=True)
    retained_version = Column(Integer, primary_key=True)
    retired_id = Column(Integer, unique=True, nullable=False)
    retired_version = Column(Integer, nullable=False)


class ChatAction(Base):
    """Immutable GitHub intent, with one durable admission to external writes."""

    __tablename__ = "chat_actions"
    __table_args__ = (UniqueConstraint("turn_id", "tool_call_id"),)

    id = Column(String(36), primary_key=True)
    turn_id = Column(ForeignKey("chat_turns.id", ondelete="CASCADE"), nullable=False)
    tool_call_id = Column(String(128), nullable=False)
    name = Column(String(64), nullable=False)
    repository = Column(String(201), nullable=False)
    repository_id = Column(String(24), nullable=False)
    arguments = Column(JSON, nullable=False)
    status = Column(String(20), nullable=False)
    result = Column(JSON, nullable=True)
    approval_source = Column(String(8), nullable=True)
    created_at = Column(UTCDateTime, default=now_utc, nullable=False)
    admitted_at = Column(UTCDateTime, nullable=True)
    finished_at = Column(UTCDateTime, nullable=True)
