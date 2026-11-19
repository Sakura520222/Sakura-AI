"""Explicitly shared generic experience and its publication audit."""

from sqlalchemy import (
    Column,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)

from backend.core.time_service import now_utc
from backend.models.database import Base
from backend.models.time_types import UTCDateTime


class GlobalExperience(Base):
    __tablename__ = "global_experiences"
    __table_args__ = (
        Index("ix_global_experience_active", "status", "expires_at", "id"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    fingerprint = Column(String(64), nullable=False, unique=True)
    content = Column(Text, nullable=False)
    keywords = Column(String(344), nullable=False)
    origin = Column(String(16), nullable=False)
    evidence = Column(Text, nullable=False)
    attested_by = Column(Integer, nullable=False)
    attested_at = Column(UTCDateTime, nullable=False, default=now_utc)
    status = Column(String(16), nullable=False)
    version = Column(Integer, nullable=False)
    published_version = Column(Integer, nullable=True)
    published_by = Column(Integer, nullable=True)
    published_at = Column(UTCDateTime, nullable=True)
    confidence = Column(String(16), nullable=True)
    expires_at = Column(UTCDateTime, nullable=True)
    updated_at = Column(UTCDateTime, nullable=False, default=now_utc)


class GlobalExperienceRevision(Base):
    __tablename__ = "global_experience_revisions"

    experience_id = Column(
        ForeignKey("global_experiences.id"),
        primary_key=True,
    )
    version = Column(Integer, primary_key=True)
    actor_user_id = Column(Integer, nullable=False)
    status = Column(String(16), nullable=False)
    content = Column(Text, nullable=False)
    keywords = Column(String(344), nullable=False)
    confidence = Column(String(16), nullable=True)
    reason = Column(String(400), nullable=True)
    expires_at = Column(UTCDateTime, nullable=True)
    created_at = Column(UTCDateTime, nullable=False, default=now_utc)


class GlobalExperienceMerge(Base):
    """Links the authoritative and revoked revisions without copying their text."""

    __tablename__ = "global_experience_merges"
    __table_args__ = (
        ForeignKeyConstraint(
            ["retained_id", "retained_version"],
            [
                "global_experience_revisions.experience_id",
                "global_experience_revisions.version",
            ],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["retired_id", "retired_version"],
            [
                "global_experience_revisions.experience_id",
                "global_experience_revisions.version",
            ],
            ondelete="CASCADE",
        ),
        UniqueConstraint("retired_id", "retired_version"),
    )

    retained_id = Column(Integer, primary_key=True)
    retained_version = Column(Integer, primary_key=True)
    retired_id = Column(Integer, nullable=False)
    retired_version = Column(Integer, nullable=False)
