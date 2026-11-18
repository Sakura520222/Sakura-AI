"""Repository memory review for instance administrators."""

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.v1.deps import require_api_super_admin
from backend.api.v1.global_memory import router as global_memory_router
from backend.api.v1.private_routes import PrivateAPIRoute
from backend.core.time_service import format_rfc3339, now_utc
from backend.models.database import RepositoryMemory, RepositoryMemoryRevision
from backend.services.memory_policy import MemoryContent
from backend.services.repository_memory_service import (
    MemoryDecision,
    revise_memory,
)
from backend.webui.deps import get_db, require_csrf_header

router = APIRouter(prefix="/memory", route_class=PrivateAPIRoute)
router.include_router(global_memory_router)


def _serialize(entry: RepositoryMemory) -> dict:
    expired = entry.expires_at is not None and entry.expires_at <= now_utc()
    return {
        "id": entry.id,
        "repository_id": str(entry.repository_id),
        "repository": entry.repository,
        "source_kind": entry.source_kind,
        "source_id": entry.source_id,
        "source_number": entry.source_number,
        "source_revision": entry.source_revision,
        "evidence": entry.evidence,
        "content": entry.content,
        "status": "expired" if expired else entry.status,
        "version": entry.version,
        "updated_at": format_rfc3339(entry.updated_at),
        "expires_at": format_rfc3339(entry.expires_at) if entry.expires_at else None,
    }


@router.get("")
async def memory_repositories(
    user=Depends(require_api_super_admin), db: AsyncSession = Depends(get_db)
):
    rows = await db.execute(
        select(
            RepositoryMemory.repository_id,
            func.max(RepositoryMemory.repository).label("repo"),
        )
        .group_by(RepositoryMemory.repository_id)
        .order_by("repo", RepositoryMemory.repository_id)
    )
    return {"items": [{"id": str(repo_id), "repo": repo} for repo_id, repo in rows]}


@router.get("/entries")
async def list_memory(
    repository_id: int = Query(gt=0, le=2**63 - 1),
    q: str = Query(default="", max_length=200),
    status: Literal["all", "candidate", "verified", "expired", "deleted"] = "all",
    before: int | None = Query(default=None, gt=0, le=2**31 - 1),
    user=Depends(require_api_super_admin),
    db: AsyncSession = Depends(get_db),
):
    statement = select(RepositoryMemory).where(
        RepositoryMemory.repository_id == repository_id
    )
    if status == "expired":
        statement = statement.where(RepositoryMemory.expires_at <= now_utc())
    elif status != "all":
        statement = statement.where(
            RepositoryMemory.status == status,
            or_(
                RepositoryMemory.expires_at.is_(None),
                RepositoryMemory.expires_at > now_utc(),
            ),
        )
    if q.strip():
        statement = statement.where(
            RepositoryMemory.content.icontains(q.strip(), autoescape=True)
        )
    if before is not None:
        statement = statement.where(RepositoryMemory.id < before)
    rows = (
        await db.scalars(statement.order_by(RepositoryMemory.id.desc()).limit(51))
    ).all()
    return {
        "items": [_serialize(row) for row in rows[:50]],
        "next": rows[49].id if len(rows) > 50 else None,
    }


@router.get("/entries/{memory_id}")
async def memory_entry(
    memory_id: int,
    user=Depends(require_api_super_admin),
    db: AsyncSession = Depends(get_db),
):
    memory = await db.get(RepositoryMemory, memory_id)
    if memory is None:
        raise HTTPException(404, "memory_unavailable")
    revisions = await db.scalars(
        select(RepositoryMemoryRevision)
        .where(RepositoryMemoryRevision.memory_id == memory_id)
        .order_by(RepositoryMemoryRevision.version.desc())
        .limit(50)
    )
    return {
        **_serialize(memory),
        "history": [
            {
                "version": revision.version,
                "status": revision.status,
                "content": revision.content,
                "created_at": format_rfc3339(revision.created_at),
                "actor_user_id": revision.actor_user_id,
            }
            for revision in revisions
        ],
    }


class ReviseMemory(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    version: int = Field(gt=0, lt=2**31 - 1)
    status: MemoryDecision
    content: MemoryContent | None = None


@router.patch("/entries/{memory_id}", dependencies=[Depends(require_csrf_header)])
async def update_memory(
    memory_id: int,
    body: ReviseMemory,
    user=Depends(require_api_super_admin),
    db: AsyncSession = Depends(get_db),
):
    current = await db.get(RepositoryMemory, memory_id)
    if current is None:
        raise HTTPException(404, "memory_unavailable")
    if body.status != "deleted" and body.content is None:
        raise HTTPException(422, "memory_content_required")
    if not await revise_memory(
        db,
        memory_id=memory_id,
        version=body.version,
        user_id=user["user_id"],
        status=body.status,
        content=body.content or "",
    ):
        raise HTTPException(409, "memory_version_conflict")
    await db.commit()
    return {"success": True}
