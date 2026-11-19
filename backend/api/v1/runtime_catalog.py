"""Administrator-only governance for host-verified runtime artifacts."""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.v1.deps import require_api_super_admin
from backend.api.v1.private_routes import PrivateAPIRoute
from backend.core.time_service import format_rfc3339
from backend.models.runtime_catalog_models import RuntimeArtifact
from backend.services import runtime_catalog as catalog
from backend.services.agent_team.sandbox_client import SandboxClientError
from backend.services.platform_runtime import PlatformRuntimeError
from backend.services.runtime_host_registry import InstalledRuntimeArtifact
from backend.webui.deps import get_db, require_csrf_header


class _PrivateCatalogRoute(PrivateAPIRoute):
    def get_route_handler(self):
        original = super().get_route_handler()

        async def handle(request):
            try:
                return await original(request)
            except (catalog.CatalogError, RequestValidationError) as exc:
                raise HTTPException(
                    exc.status if isinstance(exc, catalog.CatalogError) else 422,
                    str(exc)
                    if isinstance(exc, catalog.CatalogError)
                    else "runtime_catalog_invalid",
                    headers={
                        "Cache-Control": "no-store",
                        "Vary": "Cookie, Authorization",
                    },
                ) from None

        return handle


router = APIRouter(
    prefix="/runtime/catalog",
    tags=["Runtime catalog"],
    route_class=_PrivateCatalogRoute,
)
Revision = Annotated[int, Field(ge=0, lt=2**31 - 1)]
ArtifactID = Annotated[int, Field(gt=0, le=2**31 - 1)]


def runtime_host_registry(request: Request) -> catalog.RuntimeHostRegistry | None:
    return getattr(request.app.state, "runtime_host_registry", None)


class ArtifactView(catalog.ArtifactIdentity):
    id: int
    source: catalog.Source
    state: Literal["registered", "disabled"]
    registered_at: str
    disabled_at: str | None
    selectable: bool
    can_activate: bool


class RegistrationCandidate(catalog.ArtifactIdentity):
    source: catalog.Source


class CatalogView(BaseModel):
    backend: catalog.Backend
    default_backend: Literal["pi"] = "pi"
    revision: int
    active_id: int | None
    previous_id: int | None
    active: ArtifactView | None
    previous: ArtifactView | None
    host_inventory_available: bool
    installed_artifacts: list[InstalledRuntimeArtifact]
    registration_candidates: list[RegistrationCandidate]
    items: list[ArtifactView]
    next_before: int | None


class RegisterArtifact(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    identity: catalog.ArtifactIdentity
    expected_revision: Revision
    require_routable: bool = False


class ProbeArtifact(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    local_config_digest: Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]


class SelectionCommand(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    expected_revision: Revision


class ActivateArtifact(SelectionCommand):
    action: Literal["activate"]
    artifact_id: ArtifactID


class DisableArtifact(SelectionCommand):
    action: Literal["disable"]
    artifact_id: ArtifactID


class RollbackSelection(SelectionCommand):
    action: Literal["rollback"]


Command = Annotated[
    ActivateArtifact | DisableArtifact | RollbackSelection,
    Field(discriminator="action"),
]


class CatalogChange(BaseModel):
    revision: int


class RegisteredArtifact(CatalogChange):
    artifact_id: int


async def _artifact_view(
    item: RuntimeArtifact, registry: catalog.RuntimeHostRegistry | None
) -> ArtifactView:
    identity = catalog.artifact_identity(item)
    enabled = item.disabled_at is None
    can_activate = await catalog.can_select(registry, identity)
    return ArtifactView(
        **identity.model_dump(),
        id=item.id,
        source=item.source,
        state="registered" if enabled else "disabled",
        registered_at=format_rfc3339(item.registered_at),
        disabled_at=None if enabled else format_rfc3339(item.disabled_at),
        selectable=enabled and can_activate,
        can_activate=can_activate,
    )


@router.get("/{backend}", response_model=CatalogView)
async def get_catalog(
    backend: catalog.Backend,
    before: Annotated[int | None, Query(gt=0, le=2**31 - 1)] = None,
    _user: dict = Depends(require_api_super_admin),
    db: AsyncSession = Depends(get_db),
    registry: catalog.RuntimeHostRegistry | None = Depends(runtime_host_registry),
):
    page = await catalog.list_artifacts(db, backend, before=before)
    items = [await _artifact_view(item, registry) for item in page.artifacts]
    by_id = {item.id: item for item in items}
    for artifact_id in (page.active_id, page.previous_id):
        if artifact_id is not None and artifact_id not in by_id:
            item = await db.get(RuntimeArtifact, artifact_id)
            if item is not None and item.backend == backend:
                by_id[artifact_id] = await _artifact_view(item, registry)
    available, candidates = await catalog.registration_candidates(db, backend, registry)
    installed = await registry.diagnostics(backend) if registry is not None else ()
    return CatalogView(
        backend=backend,
        revision=page.revision,
        active_id=page.active_id,
        previous_id=page.previous_id,
        active=by_id.get(page.active_id),
        previous=by_id.get(page.previous_id),
        host_inventory_available=available,
        installed_artifacts=[item for item in installed if item.backend == backend],
        registration_candidates=[
            RegistrationCandidate(**item.identity.model_dump(), source=item.source)
            for item in candidates
        ],
        items=items,
        next_before=page.next_before,
    )


@router.post(
    "/{backend}/probe",
    response_model=InstalledRuntimeArtifact,
    dependencies=[Depends(require_csrf_header)],
)
async def probe_catalog_backend(
    backend: catalog.Backend,
    body: ProbeArtifact,
    _user: dict = Depends(require_api_super_admin),
    registry: catalog.RuntimeHostRegistry | None = Depends(runtime_host_registry),
):
    if registry is None:
        raise catalog.CatalogError("runtime_verifier_unavailable", 503)
    try:
        verified = await registry.probe_installed(backend, body.local_config_digest)
    except (SandboxClientError, PlatformRuntimeError, OSError, ValueError) as exc:
        raise catalog.CatalogError("runtime_probe_failed", 503) from exc
    if verified is None:
        raise catalog.CatalogError("runtime_artifact_unverified", 409)
    return verified


@router.post(
    "/artifacts",
    response_model=RegisteredArtifact,
    dependencies=[Depends(require_csrf_header)],
)
async def register(
    body: RegisterArtifact,
    user: dict = Depends(require_api_super_admin),
    db: AsyncSession = Depends(get_db),
    registry: catalog.RuntimeHostRegistry | None = Depends(runtime_host_registry),
):
    result, revision = await catalog.register_artifact(
        db,
        body.identity,
        actor=user["user_id"],
        expected_revision=body.expected_revision,
        registry=registry,
        require_routable=body.require_routable,
    )
    artifact_id = result.id
    await db.commit()
    return RegisteredArtifact(artifact_id=artifact_id, revision=revision)


@router.post(
    "/{backend}/selection",
    response_model=CatalogChange,
    dependencies=[Depends(require_csrf_header)],
)
async def change_selection(
    backend: catalog.Backend,
    body: Command,
    user: dict = Depends(require_api_super_admin),
    db: AsyncSession = Depends(get_db),
    registry: catalog.RuntimeHostRegistry | None = Depends(runtime_host_registry),
):
    revision = await catalog.change_selection(
        db,
        backend,
        action=body.action,
        actor=user["user_id"],
        expected_revision=body.expected_revision,
        registry=registry,
        artifact_id=body.artifact_id if body.action != "rollback" else None,
    )
    await db.commit()
    return CatalogChange(revision=revision)
