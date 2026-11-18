"""Database leases that record the liveness of individual workers."""

from sqlalchemy import Column, Index, Integer, String

from backend.models.database import Base, utc_now
from backend.models.time_types import UTCDateTime


class ServiceExecutionOwnership(Base):
    """Worker liveness during execution.

    Each worker has its own fenced token. Duplicate delivery cannot overwrite
    another worker's owner, and any live owner prevents abandoned-work recovery.
    A stopped token remains inspectable but can never be renewed after expiry.
    """

    __tablename__ = "service_execution_ownerships"
    __table_args__ = (
        Index("ix_service_execution_owner_operation", "operation_id", "expires_at"),
        Index("ix_service_execution_owner_feature_expiry", "feature", "expires_at"),
    )

    token = Column(String(32), primary_key=True)
    operation_id = Column(String(128), nullable=False)
    feature = Column(String(32), nullable=False)
    owner_id = Column(String(80), nullable=False)
    user_id = Column(Integer, nullable=True)
    state = Column(String(16), nullable=False, default="queued")
    acquired_at = Column(UTCDateTime, nullable=False, default=utc_now)
    renewed_at = Column(UTCDateTime, nullable=False, default=utc_now)
    expires_at = Column(UTCDateTime, nullable=False)
