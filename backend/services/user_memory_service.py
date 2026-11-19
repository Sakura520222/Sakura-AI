"""Explicit Chat memories with owner and immutable repository boundaries."""

import hashlib
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import and_, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from backend.core.log_sanitizer import sanitize_text
from backend.core.time_service import now_utc
from backend.models.chat_models import (
    ChatConversation,
    ChatTurn,
    UserMemory,
    UserMemoryMerge,
    UserMemoryRevision,
)
from backend.services import chat_tools
from backend.services.memory_policy import (
    MemoryDecision,
    active_verified,
    memory_fingerprint,
    memory_search_terms,
)

_CANDIDATE_DAYS = 30
_VERIFIED_DAYS = 90
_LIST_LIMIT = 25


class UserMemoryError(RuntimeError):
    def __init__(self, status: int, code: str):
        super().__init__(code)
        self.status = status
        self.code = code


@dataclass(frozen=True)
class UserMemoryScope:
    owner_id: int
    repository_id: str | None

    @property
    def key(self) -> str:
        return f"repository:{self.repository_id}" if self.repository_id else "personal"


def _owned_conversation(conversation_id: str, owner_id: int):
    return select(ChatConversation).where(
        ChatConversation.id == conversation_id,
        ChatConversation.owner_id == owner_id,
        ChatConversation.deleted_at.is_(None),
    )


async def accessible_scope(
    db: AsyncSession, conversation_id: str, user: dict, *, erase: bool = False
) -> UserMemoryScope:
    row = await db.scalar(_owned_conversation(conversation_id, user["user_id"]))
    if row is None:
        raise UserMemoryError(404, "chat_conversation_missing")
    if bool(row.repository) != bool(row.repository_id):
        raise UserMemoryError(403, "chat_repository_changed")
    if row.repository and not erase:
        # GitHub I/O precedes row locking for writes.
        repo = await chat_tools.open_repository(row.repository, user["sub"])
        if str(repo.id) != row.repository_id:
            raise UserMemoryError(403, "chat_repository_changed")
    return UserMemoryScope(row.owner_id, row.repository_id)


def _memory_in_scope(scope: UserMemoryScope):
    return (
        select(UserMemory, ChatConversation.title)
        .join(
            ChatConversation, ChatConversation.id == UserMemory.source_conversation_id
        )
        .join(
            ChatTurn,
            and_(
                ChatTurn.id == UserMemory.source_turn_id,
                ChatTurn.conversation_id == ChatConversation.id,
            ),
        )
        .where(
            UserMemory.owner_id == scope.owner_id,
            UserMemory.scope_key == scope.key,
            ChatConversation.owner_id == scope.owner_id,
            ChatConversation.repository_id == scope.repository_id,
            ChatConversation.deleted_at.is_(None),
            ChatTurn.status == "completed",
            ChatTurn.request_digest == UserMemory.source_digest,
        )
    )


async def search_memories(
    db: AsyncSession, scope: UserMemoryScope, query: str, *, before: int | None = None
):
    statement = _memory_in_scope(scope).where(UserMemory.status != "deleted")
    if query:
        statement = statement.where(
            or_(
                UserMemory.content.icontains(query, autoescape=True),
                UserMemory.evidence.icontains(query, autoescape=True),
                ChatConversation.title.icontains(query, autoescape=True),
            )
        )
    if before is not None:
        statement = statement.where(UserMemory.id < before)
    rows = (
        await db.execute(
            statement.order_by(UserMemory.id.desc()).limit(_LIST_LIMIT + 1)
        )
    ).all()
    return rows[:_LIST_LIMIT], rows[_LIST_LIMIT - 1][0].id if len(
        rows
    ) > _LIST_LIMIT else None


async def read_memory(db: AsyncSession, scope: UserMemoryScope, memory_id: int):
    row = (
        await db.execute(
            _memory_in_scope(scope).where(
                UserMemory.id == memory_id,
                UserMemory.status != "deleted",
            )
        )
    ).one_or_none()
    if row is None:
        raise UserMemoryError(404, "chat_memory_missing")
    revisions = (
        await db.scalars(
            select(UserMemoryRevision)
            .where(UserMemoryRevision.memory_id == memory_id)
            .order_by(UserMemoryRevision.version.desc())
            .limit(50)
        )
    ).all()
    return row, revisions


async def read_merge_history(
    db: AsyncSession, scope: UserMemoryScope, memory_id: int, versions: list[int]
) -> dict[int, UserMemoryMerge]:
    if not versions:
        return {}
    merge = UserMemoryMerge
    rows = await db.scalars(
        select(merge)
        .join(UserMemory, UserMemory.id == merge.retired_id)
        .where(
            merge.retained_id == memory_id,
            merge.retained_version.in_(versions),
            UserMemory.owner_id == scope.owner_id,
            UserMemory.scope_key == scope.key,
        )
    )
    return {item.retained_version: item for item in rows}


def _revision(
    memory_id: int, version: int, actor: int, status: str, content: str, expiry
):
    return UserMemoryRevision(
        memory_id=memory_id,
        version=version,
        actor_user_id=actor,
        status=status,
        content_digest=hashlib.sha256(content.encode()).hexdigest(),
        expires_at=expiry,
    )


async def capture_message(
    db: AsyncSession,
    scope: UserMemoryScope,
    conversation_id: str,
    turn_id: str,
    quote: str,
    *,
    suggested_content: str | None = None,
) -> tuple[int, bool]:
    conversation = await db.scalar(
        _owned_conversation(conversation_id, scope.owner_id)
        .where(ChatConversation.repository_id == scope.repository_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if conversation is None:
        raise UserMemoryError(404, "chat_conversation_missing")
    source = (
        await db.execute(
            select(ChatTurn.message, ChatTurn.request_digest).where(
                ChatTurn.id == turn_id,
                ChatTurn.conversation_id == conversation_id,
                ChatTurn.status == "completed",
            )
        )
    ).one_or_none()
    if source is None:
        raise UserMemoryError(404, "chat_memory_source_missing")
    if quote not in source.message:
        raise UserMemoryError(422, "chat_memory_quote_mismatch")
    evidence = sanitize_text(quote)[:2_000]
    content = sanitize_text(suggested_content) if suggested_content is not None else evidence
    if not content or len(content) > 2_000:
        raise UserMemoryError(422, "chat_memory_content_required")
    fingerprint = memory_fingerprint(evidence)
    expiry = now_utc() + timedelta(days=_CANDIDATE_DAYS)
    try:
        async with db.begin_nested():
            record = UserMemory(
                owner_id=scope.owner_id,
                scope_key=scope.key,
                source_conversation_id=conversation_id,
                source_turn_id=turn_id,
                source_digest=source.request_digest,
                fingerprint=fingerprint,
                evidence=evidence,
                content=content,
                origin="automatic" if suggested_content is not None else "manual",
                status="candidate",
                version=1,
                expires_at=expiry,
            )
            db.add(record)
            await db.flush()
            db.add(
                _revision(record.id, 1, scope.owner_id, "candidate", content, expiry)
            )
    except IntegrityError:
        existing = await db.scalar(
            select(UserMemory)
            .where(
                UserMemory.owner_id == scope.owner_id,
                UserMemory.scope_key == scope.key,
                UserMemory.fingerprint == fingerprint,
            )
            .with_for_update()
        )
        if existing is None:
            raise
        if existing.status == "deleted":
            raise UserMemoryError(409, "chat_memory_removed") from None
        return existing.id, False
    return record.id, True


async def revise_user_memory(
    db: AsyncSession,
    scope: UserMemoryScope,
    memory_id: int,
    version: int,
    decision: MemoryDecision,
    content: str | None,
) -> None:
    source_conversation_id = await db.scalar(
        select(UserMemory.source_conversation_id).where(
            UserMemory.id == memory_id,
            UserMemory.owner_id == scope.owner_id,
            UserMemory.scope_key == scope.key,
        )
    )
    if source_conversation_id is None or not await db.scalar(
        _owned_conversation(source_conversation_id, scope.owner_id)
        .where(ChatConversation.repository_id == scope.repository_id)
        .with_for_update()
    ):
        raise UserMemoryError(404, "chat_memory_missing")
    row = (
        await db.execute(
            _memory_in_scope(scope)
            .where(
                UserMemory.id == memory_id,
                UserMemory.status != "deleted",
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).first()
    if row is None:
        raise UserMemoryError(404, "chat_memory_missing")
    record, _title = row
    if record.version != version:
        raise UserMemoryError(409, "chat_memory_conflict")
    revised = sanitize_text(content or "")
    if decision != "deleted" and not revised:
        raise UserMemoryError(422, "chat_memory_content_required")
    await _write_decision(db, record, scope.owner_id, decision, revised)


async def merge_user_memories(
    db: AsyncSession,
    scope: UserMemoryScope,
    *,
    conversation_id: str,
    retained_id: int,
    retained_version: int,
    retired_id: int,
    retired_version: int,
) -> None:
    if retained_id == retired_id:
        raise UserMemoryError(422, "chat_memory_merge_same_entry")
    versions = {retained_id: retained_version, retired_id: retired_version}
    async with db.begin_nested():
        sources = (
            await db.scalars(
                select(UserMemory.source_conversation_id).where(
                    UserMemory.id.in_(versions),
                    UserMemory.owner_id == scope.owner_id,
                    UserMemory.scope_key == scope.key,
                )
            )
        ).all()
        if len(sources) != 2:
            raise UserMemoryError(404, "chat_memory_missing")
        conversations = {conversation_id, *sources}
        # Source/anchor locks precede memory locks, as in correction and erasure.
        locked = await db.scalars(
            select(ChatConversation.id)
            .where(
                ChatConversation.id.in_(conversations),
                ChatConversation.owner_id == scope.owner_id,
                ChatConversation.repository_id == scope.repository_id,
                ChatConversation.deleted_at.is_(None),
            )
            .order_by(ChatConversation.id)
            .with_for_update()
        )
        if set(locked) != conversations:
            raise UserMemoryError(404, "chat_memory_missing")
        records = (
            await db.scalars(
                _memory_in_scope(scope)
                .where(UserMemory.id.in_(versions))
                .order_by(UserMemory.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).all()
        if len(records) != 2:
            raise UserMemoryError(404, "chat_memory_missing")
        now = now_utc()
        for record in records:
            if record.version != versions[record.id]:
                raise UserMemoryError(409, "chat_memory_conflict")
            if record.status not in ("verified", "candidate") or (
                record.expires_at is not None and record.expires_at <= now
            ):
                raise UserMemoryError(409, "chat_memory_merge_unavailable")
        for record in records:
            if record.id == retained_id:
                await _write_decision(
                    db,
                    record,
                    scope.owner_id,
                    record.status,
                    record.content,
                    preserve_expiry=True,
                )
            else:
                await _write_decision(db, record, scope.owner_id, "deleted", "")
        await db.flush()
        db.add(
            UserMemoryMerge(
                retained_id=retained_id,
                retained_version=retained_version + 1,
                retired_id=retired_id,
                retired_version=retired_version + 1,
            )
        )


async def _write_decision(
    db,
    record,
    actor: int,
    decision: MemoryDecision,
    content: str,
    *,
    preserve_expiry: bool = False,
) -> None:
    version = record.version + 1
    now = now_utc()
    if decision == "deleted":
        expiry = None
        content = ""
        evidence = ""
    else:
        expiry = (
            record.expires_at
            if preserve_expiry
            else now
            + timedelta(
                days=_VERIFIED_DAYS if decision == "verified" else _CANDIDATE_DAYS
            )
        )
        evidence = record.evidence
    written = await db.execute(
        update(UserMemory)
        .where(
            UserMemory.id == record.id,
            UserMemory.owner_id == actor,
            UserMemory.version == record.version,
            UserMemory.status != "deleted",
        )
        .values(
            status=decision,
            evidence=evidence,
            content=content,
            version=version,
            updated_at=now,
            expires_at=expiry,
        )
    )
    if written.rowcount != 1:
        raise UserMemoryError(409, "chat_memory_conflict")
    db.add(_revision(record.id, version, actor, decision, content, expiry))


async def erase_conversation_memories(
    db: AsyncSession, conversation_id: str, owner_id: int
) -> None:
    """Called in the same transaction that removes an owned Chat conversation."""
    records = (
        await db.scalars(
            select(UserMemory)
            .where(
                UserMemory.source_conversation_id == conversation_id,
                UserMemory.owner_id == owner_id,
                UserMemory.status != "deleted",
            )
            .with_for_update()
        )
    ).all()
    for record in records:
        await _write_decision(db, record, owner_id, "deleted", "")


async def personal_memory_context(
    db: AsyncSession, scope: UserMemoryScope, query: str
) -> list[str]:
    terms = memory_search_terms(query)
    if not terms:
        return []
    statement = (
        _memory_in_scope(scope)
        .where(
            *active_verified(UserMemory),
            or_(
                *(UserMemory.content.icontains(term, autoescape=True) for term in terms)
            ),
        )
        .order_by(UserMemory.updated_at.desc(), UserMemory.id.desc())
        .limit(3)
    )
    rows = (await db.execute(statement)).all()
    return [record.content for record, _title in rows]
