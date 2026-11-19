"""Durable alternative-runtime artifacts and their new-admission pointers."""

from sqlalchemy import Column, ForeignKeyConstraint, Integer, String, UniqueConstraint

from backend.models.database import Base, utc_now
from backend.models.time_types import UTCDateTime


class RuntimeArtifact(Base):
    __tablename__ = "runtime_artifacts"
    __table_args__ = (
        UniqueConstraint(
            "backend",
            "version",
            "protocol",
            "digest",
            name="uq_runtime_artifact_identity",
        ),
        UniqueConstraint("backend", "id", name="uq_runtime_artifact_backend_id"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    backend = Column(String(32), nullable=False)
    version = Column(String(64), nullable=False)
    protocol = Column(String(32), nullable=False)
    digest = Column(String(71), nullable=False)
    source = Column(String(32), nullable=False)
    registered_at = Column(UTCDateTime, nullable=False, default=utc_now)
    disabled_at = Column(UTCDateTime, nullable=True)


class RuntimeSelection(Base):
    """Current and prior choices apply only to new admissions."""

    __tablename__ = "runtime_selections"
    __table_args__ = (
        ForeignKeyConstraint(
            ["backend", "active_id"],
            ["runtime_artifacts.backend", "runtime_artifacts.id"],
            name="fk_runtime_selection_active",
        ),
        ForeignKeyConstraint(
            ["backend", "previous_id"],
            ["runtime_artifacts.backend", "runtime_artifacts.id"],
            name="fk_runtime_selection_previous",
        ),
    )

    backend = Column(String(32), primary_key=True)
    active_id = Column(Integer, nullable=True)
    previous_id = Column(Integer, nullable=True)
