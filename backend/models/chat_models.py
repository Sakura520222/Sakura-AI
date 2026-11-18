"""Owner-scoped conversations, turn admissions and tool approvals."""

from sqlalchemy import (
    JSON,
    Column,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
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
    created_at = Column(UTCDateTime, default=now_utc, nullable=False)
    updated_at = Column(UTCDateTime, default=now_utc, nullable=False)


class ChatTurn(Base):
    __tablename__ = "chat_turns"
    __table_args__ = (
        UniqueConstraint("conversation_id", "request_id"),
        Index(
            "ix_chat_turns_conversation_created", "conversation_id", "created_at", "id"
        ),
    )

    id = Column(String(36), primary_key=True)
    conversation_id = Column(
        ForeignKey("chat_conversations.id", ondelete="CASCADE"), nullable=False
    )
    request_id = Column(String(36), nullable=False)
    request_digest = Column(String(64), nullable=False)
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
    created_at = Column(UTCDateTime, default=now_utc, nullable=False)
    admitted_at = Column(UTCDateTime, nullable=True)
    finished_at = Column(UTCDateTime, nullable=True)
