"""Owner-only Chat memory API."""

from contextlib import asynccontextmanager
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.v1.deps import require_api_auth
from backend.api.v1.private_routes import PrivateAPIRoute
from backend.core.time_service import format_rfc3339, now_utc
from backend.services import user_memory_service as memory
from backend.services.chat_memory_suggestions import set_suggestions_enabled
from backend.services.chat_tools import RepositoryAccessError
from backend.services.memory_policy import MemoryContent
from backend.webui.deps import get_db, require_csrf_header


class _PrivateMemoryRoute(PrivateAPIRoute):
    def get_route_handler(self):
        original = super().get_route_handler()

        async def handle(request):
            try:
                return await original(request)
            except RequestValidationError:
                return JSONResponse(
                    {"detail": "chat_memory_invalid"},
                    status_code=422,
                    headers={
                        "Cache-Control": "no-store",
                        "Vary": "Cookie, Authorization",
                    },
                )

        return handle


router = APIRouter(
    prefix="/conversations/{conversation_id}/memories", route_class=_PrivateMemoryRoute
)


class CaptureMemory(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    turn_id: UUID
    quote: str = Field(min_length=1, max_length=800, strict=True, repr=False)


class UpdateMemory(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    version: int = Field(gt=0, lt=2**31 - 1)
    status: Literal["candidate", "verified", "deleted"]
    content: MemoryContent | None = Field(default=None, repr=False)


class MergeMemories(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    retained_version: int = Field(gt=0, lt=2**31 - 1)
    retired_id: int = Field(gt=0, le=2**31 - 1)
    retired_version: int = Field(gt=0, lt=2**31 - 1)
    confirmed: bool


class SearchMemories(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    q: str = Field(max_length=200, repr=False)
    before: int | None = Field(default=None, gt=0, le=2**31 - 1)


class SuggestionConsent(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    enabled: bool


@asynccontextmanager
async def _scope(db, conversation_id: UUID, user, *, erase: bool = False):
    try:
        yield await memory.accessible_scope(db, str(conversation_id), user, erase=erase)
    except RepositoryAccessError as exc:
        raise HTTPException(403, str(exc)) from exc
    except memory.UserMemoryError as exc:
        raise HTTPException(exc.status, exc.code) from exc


def _date(value):
    return format_rfc3339(value) if value else None


def _serialize(row):
    record, title = row
    expired = record.expires_at is not None and record.expires_at <= now_utc()
    return {
        "id": record.id,
        "source_conversation_id": record.source_conversation_id,
        "source_turn_id": record.source_turn_id,
        "source_title": title,
        "evidence": record.evidence,
        "content": record.content,
        "origin": record.origin,
        "status": "expired" if expired else record.status,
        "version": record.version,
        "updated_at": _date(record.updated_at),
        "expires_at": _date(record.expires_at),
    }


@router.get("")
async def memories(
    conversation_id: UUID,
    before: int | None = Query(default=None, gt=0, le=2**31 - 1),
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(require_api_auth),
):
    async with _scope(db, conversation_id, user) as scope:
        rows, cursor = await memory.search_memories(db, scope, "", before=before)
        return {"items": [_serialize(row) for row in rows], "next": cursor}


@router.post("/search", dependencies=[Depends(require_csrf_header)])
async def search(
    conversation_id: UUID,
    body: SearchMemories,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(require_api_auth),
):
    async with _scope(db, conversation_id, user) as scope:
        rows, cursor = await memory.search_memories(db, scope, body.q, before=body.before)
        return {"items": [_serialize(row) for row in rows], "next": cursor}


@router.post("", dependencies=[Depends(require_csrf_header)])
async def capture(
    conversation_id: UUID,
    body: CaptureMemory,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(require_api_auth),
):
    async with _scope(db, conversation_id, user) as scope:
        memory_id, created = await memory.capture_message(
            db,
            scope,
            str(conversation_id),
            str(body.turn_id),
            body.quote,
        )
        await db.commit()
        return {"id": memory_id, "created": created}


@router.put("/suggestions", dependencies=[Depends(require_csrf_header)])
async def update_suggestion_consent(
    conversation_id: UUID,
    body: SuggestionConsent,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(require_api_auth),
):
    async with _scope(db, conversation_id, user, erase=not body.enabled) as scope:
        await set_suggestions_enabled(db, scope, str(conversation_id), body.enabled)
        await db.commit()
        return {"enabled": body.enabled}


@router.get("/{memory_id}")
async def read_record(
    conversation_id: UUID,
    memory_id: int,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(require_api_auth),
):
    async with _scope(db, conversation_id, user) as scope:
        row, revisions = await memory.read_memory(db, scope, memory_id)
        merges = await memory.read_merge_history(
            db, scope, memory_id, [item.version for item in revisions]
        )
        history = []
        for item in revisions:
            revision = {
                "version": item.version,
                "status": item.status,
                "created_at": _date(item.created_at),
            }
            if (merge := merges.get(item.version)) is not None:
                revision["replaced"] = {
                    "id": merge.retired_id,
                    "version": merge.retired_version,
                }
            history.append(revision)
        return {**_serialize(row), "history": history}


@router.patch("/{memory_id}", dependencies=[Depends(require_csrf_header)])
async def revise_record(
    conversation_id: UUID,
    memory_id: int,
    body: UpdateMemory,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(require_api_auth),
):
    async with _scope(
        db, conversation_id, user, erase=body.status == "deleted"
    ) as scope:
        await memory.revise_user_memory(
            db, scope, memory_id, body.version, body.status, body.content
        )
        await db.commit()
        return {"id": memory_id, "version": body.version + 1}


@router.post("/{memory_id}/merge", dependencies=[Depends(require_csrf_header)])
async def merge_records(
    conversation_id: UUID,
    memory_id: Annotated[int, Path(gt=0, le=2**31 - 1)],
    body: MergeMemories,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(require_api_auth),
):
    async with _scope(db, conversation_id, user) as scope:
        if not body.confirmed:
            raise memory.UserMemoryError(422, "chat_memory_merge_confirmation_required")
        await memory.merge_user_memories(
            db,
            scope,
            conversation_id=str(conversation_id),
            retained_id=memory_id,
            retained_version=body.retained_version,
            retired_id=body.retired_id,
            retired_version=body.retired_version,
        )
        await db.commit()
        return {"id": memory_id, "version": body.retained_version + 1}
