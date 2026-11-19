"""Instance-admin governance for shareable global experience."""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.v1.deps import require_api_super_admin
from backend.api.v1.private_routes import PrivateAPIRoute
from backend.core.time_service import format_rfc3339, now_utc
from backend.models.global_memory_models import (
    GlobalExperience,
    GlobalExperienceMerge,
    GlobalExperienceRevision,
)
from backend.services import global_memory_service as memory
from backend.services.memory_policy import MemoryContent
from backend.webui.deps import get_db, require_csrf_header


class _PrivateGlobalMemoryRoute(PrivateAPIRoute):
    def get_route_handler(self):
        original = super().get_route_handler()

        async def handle(request):
            try:
                return await original(request)
            except RequestValidationError:
                return JSONResponse(
                    {"detail": "global_memory_invalid"},
                    status_code=422,
                    headers={
                        "Cache-Control": "no-store",
                        "Vary": "Cookie, Authorization",
                    },
                )
            except memory.GlobalExperienceError as exc:
                raise HTTPException(
                    exc.status,
                    exc.code,
                    headers={
                        "Cache-Control": "no-store",
                        "Vary": "Cookie, Authorization",
                    },
                ) from None

        return handle


router = APIRouter(
    prefix="/global", tags=["Global experience"], route_class=_PrivateGlobalMemoryRoute
)
Keyword = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=2, max_length=40)
]
Keywords = Annotated[list[Keyword], Field(min_length=1, max_length=8)]
StatusFilter = Literal["all", "candidate", "verified", "revoked", "expired"]


class CreateExperience(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    source: MemoryContent = Field(repr=False)
    keywords: Keywords
    attested: bool
    assisted: bool = False


class ReviseExperience(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    version: int = Field(gt=0, lt=2**31 - 1)
    decision: memory.Decision
    content: MemoryContent | None = Field(default=None, repr=False)
    keywords: Keywords | None = None
    confidence: memory.Confidence | None = None
    reason: str | None = Field(default=None, min_length=1, max_length=400, repr=False)
    days: int = Field(default=180, ge=1, le=365)
    confirmed: bool = False


class MergeExperience(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    retained_version: int = Field(gt=0, lt=2**31 - 1)
    retired_id: int = Field(gt=0, le=2**31 - 1)
    retired_version: int = Field(gt=0, lt=2**31 - 1)
    reason: str = Field(min_length=1, max_length=400, repr=False)
    confirmed: bool


class SearchExperience(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    q: str = Field(default="", max_length=200, repr=False)
    status: StatusFilter = "all"
    before: int | None = Field(default=None, gt=0, le=2**31 - 1)


def _date(value):
    return format_rfc3339(value) if value else None


def _serialize(row: GlobalExperience) -> dict:
    expired = (
        row.status == "verified"
        and row.expires_at is not None
        and row.expires_at <= now_utc()
    )
    return {
        "id": row.id,
        "content": row.content,
        "keywords": memory.experience_keywords(row.keywords),
        "origin": row.origin,
        "evidence": row.evidence,
        "attested_by": row.attested_by,
        "attested_at": _date(row.attested_at),
        "status": "expired" if expired else row.status,
        "version": row.version,
        "confidence": row.confidence,
        "published_by": row.published_by,
        "published_at": _date(row.published_at),
        "expires_at": _date(row.expires_at),
    }


async def _list(db, status: StatusFilter, before: int | None, q: str = ""):
    row = GlobalExperience
    statement = select(row)
    if status == "expired":
        statement = statement.where(
            row.status == "verified", row.expires_at <= now_utc()
        )
    elif status == "verified":
        statement = statement.where(
            row.status == "verified", row.expires_at > now_utc()
        )
    elif status != "all":
        statement = statement.where(row.status == status)
    if q:
        statement = statement.where(
            or_(
                row.content.icontains(q, autoescape=True),
                row.keywords.icontains(q, autoescape=True),
            )
        )
    if before is not None:
        statement = statement.where(row.id < before)
    records = (await db.scalars(statement.order_by(row.id.desc()).limit(26))).all()
    return {
        "items": [_serialize(item) for item in records[:25]],
        "next": records[24].id if len(records) > 25 else None,
    }


@router.get("/entries")
async def experiences(
    status: StatusFilter = "all",
    before: int | None = Query(default=None, gt=0, le=2**31 - 1),
    user=Depends(require_api_super_admin),
    db: AsyncSession = Depends(get_db),
):
    return await _list(db, status, before)


@router.post("/search", dependencies=[Depends(require_csrf_header)])
async def search(
    body: SearchExperience,
    user=Depends(require_api_super_admin),
    db: AsyncSession = Depends(get_db),
):
    return await _list(db, body.status, body.before, body.q)


@router.post("/entries", status_code=201, dependencies=[Depends(require_csrf_header)])
async def create_record(
    body: CreateExperience,
    user=Depends(require_api_super_admin),
    db: AsyncSession = Depends(get_db),
):
    identity = await memory.add_global_experience(
        db,
        actor=user["user_id"],
        source=body.source,
        keywords=body.keywords,
        attested=body.attested,
        assisted=body.assisted,
    )
    await db.commit()
    return {"id": identity}


@router.get("/entries/{experience_id}")
async def experience(
    experience_id: Annotated[int, Path(gt=0, le=2**31 - 1)],
    user=Depends(require_api_super_admin),
    db: AsyncSession = Depends(get_db),
):
    row = await memory.read_experience(db, experience_id)
    revisions = (
        await db.scalars(
            select(GlobalExperienceRevision)
            .where(GlobalExperienceRevision.experience_id == experience_id)
            .order_by(GlobalExperienceRevision.version.desc())
            .limit(50)
        )
    ).all()
    versions = [item.version for item in revisions]
    merge = GlobalExperienceMerge
    linked = await db.scalars(
        select(merge).where(
            or_(
                and_(
                    merge.retained_id == experience_id,
                    merge.retained_version.in_(versions),
                ),
                and_(
                    merge.retired_id == experience_id,
                    merge.retired_version.in_(versions),
                ),
            )
        )
    )
    merges_by_version = {}
    for item in linked:
        kept = item.retained_id == experience_id
        merges_by_version[item.retained_version if kept else item.retired_version] = {
            "retained": kept,
            "other_id": item.retired_id if kept else item.retained_id,
            "other_version": item.retired_version if kept else item.retained_version,
        }
    history = []
    for item in revisions:
        entry = {
            "version": item.version,
            "status": item.status,
            "confidence": item.confidence,
            "actor_user_id": item.actor_user_id,
            "reason": item.reason,
            "content": item.content,
            "keywords": memory.experience_keywords(item.keywords),
            "created_at": _date(item.created_at),
            "expires_at": _date(item.expires_at),
        }
        if item.version in merges_by_version:
            entry["merge"] = merges_by_version[item.version]
        history.append(entry)
    return {**_serialize(row), "history": history}


@router.patch("/entries/{experience_id}", dependencies=[Depends(require_csrf_header)])
async def change_record(
    experience_id: Annotated[int, Path(gt=0, le=2**31 - 1)],
    body: ReviseExperience,
    user=Depends(require_api_super_admin),
    db: AsyncSession = Depends(get_db),
):
    if body.decision == "publish" and not body.confirmed:
        raise memory.GlobalExperienceError(422, "global_memory_review_required")
    version = await memory.revise_experience(
        db,
        experience_id=experience_id,
        actor=user["user_id"],
        version=body.version,
        decision=body.decision,
        content=body.content,
        keywords=body.keywords,
        confidence=body.confidence,
        reason=body.reason,
        days=body.days,
    )
    await db.commit()
    return {"id": experience_id, "version": version}


@router.post(
    "/entries/{experience_id}/merge", dependencies=[Depends(require_csrf_header)]
)
async def merge_records(
    experience_id: Annotated[int, Path(gt=0, le=2**31 - 1)],
    body: MergeExperience,
    user=Depends(require_api_super_admin),
    db: AsyncSession = Depends(get_db),
):
    if not body.confirmed:
        raise memory.GlobalExperienceError(
            422, "global_memory_merge_confirmation_required"
        )
    version = await memory.merge_experiences(
        db,
        retained_id=experience_id,
        retained_version=body.retained_version,
        retired_id=body.retired_id,
        retired_version=body.retired_version,
        actor=user["user_id"],
        reason=body.reason,
    )
    await db.commit()
    return {"id": experience_id, "version": version}
