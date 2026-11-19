"""Version governance for exact, host-verified runtime artifacts.

The catalog chooses artifacts for new admissions. A registered host factory
must persist a pin alongside its task admission and use that pin for recovery.
The catalog never changes an existing sandboxd session or the Pi default.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from backend.core.time_service import now_utc
from backend.models.admin_action_log import AdminActionLog
from backend.models.database import ConfigRevision
from backend.models.runtime_catalog_models import RuntimeArtifact, RuntimeSelection
from backend.services.config_store import lock_config

if TYPE_CHECKING:
    from backend.services.runtime_host_registry import InstalledRuntimeArtifact

Backend = Literal["codex_app_server", "claude_code", "opencode"]
Source = Literal["sandboxd", "trusted_registry"]
Decision = Literal["activate", "disable", "rollback"]
_PROTOCOLS = {
    "codex_app_server": "jsonl",
    "claude_code": "claude-agent-sdk",
    "opencode": "acp-v1",
}
_TRUSTED_SOURCES = ("sandboxd", "trusted_registry")


class ArtifactIdentity(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    backend: Backend
    version: Annotated[
        str,
        Field(
            max_length=64,
            pattern=r"^[0-9]+(?:\.[0-9]+){2}(?:-[a-z0-9.-]+)?(?:\+[a-z0-9.-]+)?$",
        ),
    ]
    protocol: Literal["jsonl", "claude-agent-sdk", "acp-v1"]
    digest: Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]

    @model_validator(mode="after")
    def check_protocol(self):
        if _PROTOCOLS[self.backend] != self.protocol:
            raise ValueError("Unsupported protocol for this backend")
        return self


@dataclass(frozen=True)
class VerifiedArtifact:
    identity: ArtifactIdentity
    source: Source


class RuntimeHostRegistry(Protocol):
    async def diagnostics(self, backend: Backend) -> Sequence[InstalledRuntimeArtifact]:
        """List installed images validated against the host's enrollment."""

    async def probe_installed(
        self, backend: Backend, local_config_digest: str
    ) -> InstalledRuntimeArtifact | None:
        """Probe an installed protocol without accepting model or workspace input."""

    async def list_candidates(self, backend: Backend) -> Sequence[ArtifactIdentity]:
        """List exact identities from the trusted host's release inventory."""

    async def verify(self, identity: ArtifactIdentity) -> VerifiedArtifact | None:
        """Authenticate source provenance, exact bytes, version and protocol."""

    async def can_route(self, identity: ArtifactIdentity) -> bool:
        """Check an actual admitted host factory for the exact trusted identity."""


class RuntimePin(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    artifact_id: Annotated[int, Field(gt=0, le=2**31 - 1)]
    identity: ArtifactIdentity
    admitted_revision: Annotated[int, Field(gt=0, le=2**31 - 1)]


@dataclass(frozen=True)
class CatalogPage:
    revision: int
    active_id: int | None
    previous_id: int | None
    artifacts: list[RuntimeArtifact]
    next_before: int | None


class CatalogError(RuntimeError):
    def __init__(self, code: str, status: int):
        super().__init__(code)
        self.status = status


def _key(backend: Backend) -> str:
    return f"runtime-catalog/{backend}"


def artifact_identity(row: RuntimeArtifact) -> ArtifactIdentity:
    return ArtifactIdentity.model_validate(row, from_attributes=True)


async def _select(db: AsyncSession, backend: Backend, *, lock: bool = False):
    return await db.get(
        RuntimeSelection, backend, with_for_update=lock, populate_existing=lock
    )


async def _artifact(
    db: AsyncSession, backend: Backend, artifact_id: int, *, lock: bool = False
):
    query = select(RuntimeArtifact).where(
        RuntimeArtifact.backend == backend, RuntimeArtifact.id == artifact_id
    )
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    row = await db.scalar(query)
    if row is None:
        raise CatalogError("runtime_artifact_missing", 404)
    return row


async def list_artifacts(
    db: AsyncSession, backend: Backend, *, before: int | None = None
) -> CatalogPage:
    control = await db.get(ConfigRevision, _key(backend))
    selection = await _select(db, backend)
    query = select(RuntimeArtifact).where(RuntimeArtifact.backend == backend)
    if before is not None:
        query = query.where(RuntimeArtifact.id < before)
    rows = (await db.scalars(query.order_by(RuntimeArtifact.id.desc()).limit(26))).all()
    return CatalogPage(
        revision=control.revision if control else 0,
        active_id=selection.active_id if selection else None,
        previous_id=selection.previous_id if selection else None,
        artifacts=list(rows[:25]),
        next_before=rows[24].id if len(rows) > 25 else None,
    )


async def _verified(
    registry: RuntimeHostRegistry | None, identity: ArtifactIdentity
) -> VerifiedArtifact:
    if registry is None:
        raise CatalogError("runtime_verifier_unavailable", 503)
    try:
        proof = await registry.verify(identity)
    except Exception:
        raise CatalogError("runtime_verifier_unavailable", 503) from None
    if (
        not isinstance(proof, VerifiedArtifact)
        or proof.identity != identity
        or proof.source not in _TRUSTED_SOURCES
    ):
        raise CatalogError("runtime_artifact_unverified", 422)
    return proof


async def _require_route(
    registry: RuntimeHostRegistry | None, identity: ArtifactIdentity
) -> VerifiedArtifact:
    proof = await _verified(registry, identity)
    assert registry is not None
    try:
        routable = await registry.can_route(identity)
    except Exception:
        routable = False
    if routable is not True:
        raise CatalogError("runtime_artifact_not_routable", 409)
    return proof


async def can_select(
    registry: RuntimeHostRegistry | None, identity: ArtifactIdentity
) -> bool:
    try:
        await _require_route(registry, identity)
    except CatalogError:
        return False
    return True


async def registration_candidates(
    db: AsyncSession, backend: Backend, registry: RuntimeHostRegistry | None
) -> tuple[bool, list[VerifiedArtifact]]:
    """Offer only unregistered releases the host can verify and start."""
    if registry is None:
        return False, []
    try:
        offered = await registry.list_candidates(backend)
        if not isinstance(offered, Sequence):
            return False, []
        identities = {
            item: (item.version, item.protocol, item.digest)
            for item in offered[:25]
            if isinstance(item, ArtifactIdentity) and item.backend == backend
        }
    except Exception:
        return False, []
    if not identities:
        return True, []
    fields = (RuntimeArtifact.version, RuntimeArtifact.protocol, RuntimeArtifact.digest)
    rows = await db.execute(
        select(*fields).where(
            RuntimeArtifact.backend == backend,
            tuple_(*fields).in_(list(identities.values())),
        )
    )
    existing = {tuple(row) for row in rows}
    candidates = []
    for identity, key in identities.items():
        if key in existing:
            continue
        try:
            candidates.append(await _require_route(registry, identity))
        except CatalogError:
            continue
    return True, candidates


def _expect(control: ConfigRevision, revision: int) -> None:
    if control.revision != revision:
        raise CatalogError("runtime_catalog_conflict", 409)


def _audit(db, control, actor, action, artifact, *, active_id, previous_id):
    control.revision += 1
    db.add(
        AdminActionLog(
            admin_id=actor,
            action=f"runtime_{action}",
            target_type="runtime_artifact",
            target_id=str(artifact.id),
            detail=json.dumps(
                {
                    **artifact_identity(artifact).model_dump(),
                    "source": artifact.source,
                    "active_id": active_id,
                    "previous_id": previous_id,
                    "revision": control.revision,
                }
            ),
        )
    )


async def register_artifact(
    db: AsyncSession,
    identity: ArtifactIdentity,
    *,
    actor: int,
    expected_revision: int,
    registry: RuntimeHostRegistry | None,
    require_routable: bool = False,
) -> tuple[RuntimeArtifact, int]:
    proof = await (_require_route if require_routable else _verified)(
        registry, identity
    )
    async with db.begin_nested():
        control = await lock_config(db, _key(identity.backend))
        existing = await db.scalar(
            select(RuntimeArtifact).filter_by(**identity.model_dump()).with_for_update()
        )
        if existing is not None:
            return existing, control.revision
        _expect(control, expected_revision)
        artifact = RuntimeArtifact(**identity.model_dump(), source=proof.source)
        db.add(artifact)
        await db.flush()
        selected = await _select(db, identity.backend, lock=True)
        _audit(
            db,
            control,
            actor,
            "register",
            artifact,
            active_id=selected.active_id if selected else None,
            previous_id=selected.previous_id if selected else None,
        )
        return artifact, control.revision


async def change_selection(
    db: AsyncSession,
    backend: Backend,
    *,
    action: Decision,
    actor: int,
    expected_revision: int,
    registry: RuntimeHostRegistry | None,
    artifact_id: int | None = None,
) -> int:
    identity = None
    if action != "disable":
        # Release both the connection and its read snapshot before asking the
        # host. The write transaction rechecks all state under the DB lock.
        async with AsyncSession(db.bind) as preview:
            if action == "rollback":
                earlier = await _select(preview, backend)
                artifact_id = earlier.previous_id if earlier else None
                if artifact_id is None:
                    raise CatalogError("runtime_rollback_unavailable", 409)
            if artifact_id is None:
                raise CatalogError("runtime_artifact_missing", 404)
            artifact = await _artifact(preview, backend, artifact_id)
            if action == "rollback" and artifact.disabled_at is not None:
                raise CatalogError("runtime_artifact_disabled", 409)
            identity = artifact_identity(artifact)
        await _require_route(registry, identity)
    if artifact_id is None:
        raise CatalogError("runtime_artifact_missing", 404)

    async with db.begin_nested():
        control = await lock_config(db, _key(backend))
        _expect(control, expected_revision)
        selected = await _select(db, backend, lock=True)
        if action == "rollback" and (
            selected is None or selected.previous_id != artifact_id
        ):
            raise CatalogError("runtime_catalog_conflict", 409)
        artifact = await _artifact(db, backend, artifact_id, lock=True)
        if identity is not None and artifact_identity(artifact) != identity:
            raise CatalogError("runtime_catalog_conflict", 409)
        if action == "disable":
            if artifact.disabled_at is not None:
                return control.revision
            artifact.disabled_at = now_utc()
            if selected is not None and selected.active_id == artifact_id:
                selected.active_id = None
        else:
            if artifact.disabled_at is not None:
                if action != "activate":
                    raise CatalogError("runtime_artifact_disabled", 409)
                artifact.disabled_at = None
            if selected is None:
                selected = RuntimeSelection(backend=backend)
                db.add(selected)
            if selected.active_id == artifact_id:
                return control.revision
            if (
                selected.active_id is not None
                or action == "rollback"
                or selected.previous_id == artifact_id
            ):
                selected.previous_id = selected.active_id
            selected.active_id = artifact_id
        _audit(
            db,
            control,
            actor,
            action,
            artifact,
            active_id=selected.active_id if selected else None,
            previous_id=selected.previous_id if selected else None,
        )
        return control.revision


async def preview_active_runtime(
    db: AsyncSession, backend: Backend, registry: RuntimeHostRegistry | None
) -> tuple[int, ArtifactIdentity]:
    selected = await _select(db, backend)
    if selected is None or selected.active_id is None:
        raise CatalogError("runtime_selection_unavailable", 409)
    artifact = await _artifact(db, backend, selected.active_id)
    if artifact.disabled_at is not None:
        raise CatalogError("runtime_selection_unavailable", 409)
    identity = artifact_identity(artifact)
    await _require_route(registry, identity)
    return artifact.id, identity


async def pin_active_runtime(
    db: AsyncSession, backend: Backend, registry: RuntimeHostRegistry | None
) -> RuntimePin:
    """Check the host and hold the catalog lock through the caller's admission commit."""
    async with AsyncSession(db.bind) as preview:
        artifact_id, identity = await preview_active_runtime(preview, backend, registry)
    control = await lock_config(db, _key(backend))
    selected = await _select(db, backend, lock=True)
    artifact = await _artifact(db, backend, artifact_id, lock=True)
    if (
        selected is None
        or control.revision <= 0
        or selected.active_id != artifact_id
        or artifact.disabled_at is not None
        or artifact_identity(artifact) != identity
    ):
        raise CatalogError("runtime_catalog_conflict", 409)
    return RuntimePin(
        artifact_id=artifact_id, identity=identity, admitted_revision=control.revision
    )


async def resolve_pinned_runtime(
    db: AsyncSession, pin: RuntimePin, registry: RuntimeHostRegistry | None
) -> ArtifactIdentity:
    """Revalidate an earlier pin without substituting the catalog's new selection."""
    artifact = await _artifact(db, pin.identity.backend, pin.artifact_id)
    if artifact_identity(artifact) != pin.identity:
        raise CatalogError("runtime_pin_mismatch", 409)
    await _require_route(registry, pin.identity)
    return pin.identity
