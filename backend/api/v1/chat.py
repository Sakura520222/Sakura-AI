"""Private conversation API and the authoritative GitHub approval boundary."""

import base64
import json
from contextlib import aclosing
from typing import Literal, TypedDict
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.types import Receive, Scope, Send

from backend.api.v1.chat_memory import router as memory_router
from backend.api.v1.deps import require_api_auth
from backend.api.v1.private_routes import PrivateAPIRoute
from backend.core.ai_protocol.role_config import ROLE_MAIN, resolve_role_from_config
from backend.core.time_service import format_rfc3339, now_utc
from backend.models.chat_models import ChatAction, ChatConversation, ChatTurn
from backend.services import (
    chat_codex_read_only,
    chat_followups,
    chat_native_text,
    chat_service,
    chat_tools,
)
from backend.services.chat_execution_scope import (
    ChatComposerRuntime,
    ChatRuntime,
    chat_runtime,
)
from backend.services.chat_mcp import chat_mcp_reads_granted
from backend.services.platform_runtime import get_platform_runtime
from backend.webui.deps import get_db, require_csrf_header

router = APIRouter(prefix="/chat", tags=["Chat"], route_class=PrivateAPIRoute)
router.include_router(memory_router)


class ChatInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class NewConversation(ChatInput):
    title: str = Field(min_length=1, max_length=160)
    repository: str | None = Field(default=None, min_length=3, max_length=201)
    mcp_reads_enabled: bool = Field(default=False, strict=True)


class EditConversation(ChatInput):
    title: str | None = Field(default=None, min_length=1, max_length=160)
    archived: bool | None = None
    mcp_reads_enabled: bool | None = Field(default=None, strict=True)


class SendTurn(ChatInput):
    request_id: UUID
    message: str = Field(max_length=20_000)
    image: str | None = Field(
        default=None, min_length=1, max_length=1_048_576, repr=False
    )
    image_mime_type: Literal["image/png", "image/jpeg", "image/webp"] | None = None
    model_option_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    reasoning_effort: chat_service.ReasoningEffort | None = None
    approval_mode: chat_service.ApprovalMode = "ask"
    runtime_backend: ChatComposerRuntime = "pi"

    @model_validator(mode="after")
    def require_content(self):
        if bool(self.image) != bool(self.image_mime_type) or not (
            self.message or self.image
        ):
            raise ValueError("A message or a complete image attachment is required")
        return self


class SendCodexReadOnlyTurn(ChatInput):
    request_id: UUID
    message: str = Field(min_length=1, max_length=20_000)
    model_option_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class NativeChatModel(BaseModel):
    id: str
    label: str
    provider: str


class CodexReadOnlyOptions(BaseModel):
    backend: Literal["codex_app_server"] = "codex_app_server"
    scope: Literal["cloud_task_evidence"] = "cloud_task_evidence"
    available: bool
    models: list[NativeChatModel]


class NativeTextChatOptions(BaseModel):
    available: bool
    version: str | None
    models: list[NativeChatModel]


class DecideAction(ChatInput):
    approve: bool = Field(strict=True)


class EditTurnApproval(ChatInput):
    approval_mode: chat_service.ApprovalMode


class FollowupInput(ChatInput):
    request_id: UUID
    message: str = Field(min_length=1, max_length=20_000)
    delivery: chat_followups.FollowupDelivery = "steer"
    model_option_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    reasoning_effort: chat_service.ReasoningEffort | None = None
    approval_mode: chat_service.ApprovalMode = "ask"
    runtime_backend: ChatComposerRuntime = "pi"


class FollowupView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    message: str
    delivery: chat_followups.FollowupDelivery
    state: Literal["pending", "delivered", "cancelled"]
    runtime_backend: ChatComposerRuntime


class FollowupsView(BaseModel):
    items: list[FollowupView]


class ChatModelOption(BaseModel):
    id: str
    label: str
    provider: str
    vision: bool
    efforts: tuple[str, ...]


class ChatApprovalModeOption(BaseModel):
    id: chat_service.ApprovalMode
    available: bool


class ChatOptions(BaseModel):
    models: list[ChatModelOption]
    approval_modes: list[ChatApprovalModeOption]
    default_approval_mode: chat_service.ApprovalMode


class _ChatTurnStream(StreamingResponse):
    def __init__(self, admission: chat_service.TurnAdmission):
        super().__init__(
            (), media_type="text/event-stream", headers={"X-Accel-Buffering": "no"}
        )
        self.admission = admission

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        started = False
        async with aclosing(chat_service.stream_turn(self.admission)) as stream:

            async def events():
                nonlocal started
                started = True
                async for event in stream:
                    yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"

            self.body_iterator = events()
            try:
                await super().__call__(scope, receive, send)
            finally:
                # A failed response header can prevent the first iteration.
                if not started:
                    await chat_service.cancel_unstarted_turn(self.admission)


class ChatConversationResponse(TypedDict):
    id: str
    title: str
    repository: str | None
    archived_at: str | None
    updated_at: str | None
    running: bool
    memory_suggestions_enabled: bool
    mcp_reads_enabled: bool


class ActivePiApproval(TypedDict):
    turn_id: str
    approval_mode: chat_service.ApprovalMode


class ChatConversationDetailResponse(ChatConversationResponse):
    mcp_reads_granted: bool
    running_runtime: ChatRuntime | None
    running_model_option_id: str | None
    active_pi_approval: ActivePiApproval | None
    turns: list[dict]
    actions: list[dict]
    next: int | None


def _date(value):
    return format_rfc3339(value) if value else None


def _conversation(row: ChatConversation) -> ChatConversationResponse:
    return {
        "id": row.id,
        "title": row.title,
        "repository": row.repository,
        "archived_at": _date(row.archived_at),
        "updated_at": _date(row.updated_at),
        "running": bool(row.active_until and row.active_until > now_utc()),
        "memory_suggestions_enabled": row.memory_suggestions_enabled,
        "mcp_reads_enabled": row.mcp_reads_enabled,
    }


def _turn(row: ChatTurn, conversation: ChatConversation) -> dict:
    expired = row.status == "running" and (
        row.id != conversation.active_turn_id
        or conversation.active_until is None
        or conversation.active_until <= now_utc()
    )
    runtime = chat_runtime(row.codex_image_digest, row.runtime_pin)
    return {
        "id": row.id,
        "message": row.message,
        "answer": row.answer,
        "has_image": bool(row.image_mime_type),
        "created_at": _date(row.created_at),
        "status": "failed" if expired else row.status,
        "error": "chat_interrupted" if expired else row.error_code,
        "tool_events": row.tool_events,
        **({"runtime": runtime} if runtime != "pi" else {}),
        **(
            {"runtime_version": row.runtime_pin["identity"]["version"]}
            if runtime in ("opencode", "claude_code")
            else {}
        ),
    }


def _action(action: ChatAction, conversation: ChatConversation) -> dict:
    status, result = chat_service.action_outcome(action, conversation)
    return {
        "id": action.id,
        "turn_id": action.turn_id,
        "name": action.name,
        "status": status,
        "repository": action.repository,
        "arguments": action.arguments,
        "approval_source": action.approval_source,
        "result": result,
    }


@router.get("/capabilities")
async def capabilities(user: dict = Depends(require_api_auth)):
    chain = await resolve_role_from_config(ROLE_MAIN)
    candidates = chain.candidates if chain else []
    return {
        "runtime_available": get_platform_runtime().available(),
        "model_available": bool(candidates),
        "image_input": bool(candidates)
        and all(candidate.model.capabilities.vision for candidate in candidates),
    }


@router.get("/options", response_model=ChatOptions)
async def chat_options(_user: dict = Depends(require_api_auth)):
    chain = await resolve_role_from_config(ROLE_MAIN)
    models = {}
    for candidate in chain.candidates if chain else ():
        option_id = chat_service.chat_model_option_id(candidate)
        models[option_id] = ChatModelOption(
            id=option_id,
            label=candidate.model.display_name or candidate.model.model_id,
            provider=candidate.provider.label,
            vision=candidate.model.capabilities.vision,
            efforts=chat_service.chat_model_efforts(candidate),
        )
    runtime_available = get_platform_runtime().available()
    return ChatOptions(
        models=list(models.values()),
        approval_modes=[
            ChatApprovalModeOption(
                id=mode, available=mode == "ask" or runtime_available
            )
            for mode in chat_service.CHAT_APPROVAL_MODES
        ],
        default_approval_mode="ask",
    )


def _native_text_route(
    request: Request, backend: ChatComposerRuntime
) -> chat_native_text.NativeTextChatRoute | None:
    if backend == "pi":
        return None
    enrollment_key = "opencode_enrollment" if backend == "opencode" else "claude_enrollment"
    enrollment = getattr(request.app.state, enrollment_key, None)
    registry = getattr(request.app.state, "runtime_host_registry", None)
    if enrollment is None or registry is None:
        return None
    return chat_native_text.NativeTextChatRoute(enrollment, registry, backend)


@router.get("/opencode", response_model=NativeTextChatOptions)
async def opencode_options(
    request: Request,
    db: AsyncSession = Depends(get_db),
    _user: dict = Depends(require_api_auth),
):
    return await _native_text_options(db, _native_text_route(request, "opencode"))


@router.get("/claude", response_model=NativeTextChatOptions)
async def claude_options(
    request: Request,
    db: AsyncSession = Depends(get_db),
    _user: dict = Depends(require_api_auth),
):
    return await _native_text_options(db, _native_text_route(request, "claude_code"))


async def _native_text_options(
    db: AsyncSession, route: chat_native_text.NativeTextChatRoute | None
) -> NativeTextChatOptions:
    identity, candidates = await chat_native_text.available_models(
        db, route
    )
    return NativeTextChatOptions(
        available=identity is not None,
        version=identity.version if identity else None,
        models=[
            NativeChatModel(
                id=chat_service.chat_model_option_id(model),
                label=model.model.display_name or model.model.model_id,
                provider=model.provider.label,
            )
            for model in candidates
        ],
    )


@router.get("/conversations")
async def conversations(
    q: str = Query(default="", max_length=200),
    archived: bool = False,
    offset: int = Query(default=0, ge=0, le=100_000),
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(require_api_auth),
):
    rows = await chat_service.list_conversations(
        db, user["user_id"], q.strip(), archived, offset
    )
    return {
        "items": [_conversation(row) for row in rows[:50]],
        "next": offset + 50 if len(rows) > 50 else None,
    }


@router.post(
    "/conversations", status_code=201, dependencies=[Depends(require_csrf_header)]
)
async def create_conversation(
    body: NewConversation,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(require_api_auth),
):
    repository = body.repository
    repository_id = None
    if body.mcp_reads_enabled and not repository:
        raise HTTPException(422, "chat_mcp_repository_required")
    if repository:
        try:
            repo = await chat_tools.open_repository(repository, user["sub"])
        except chat_tools.RepositoryAccessError as exc:
            raise HTTPException(403, str(exc)) from exc
        repository, repository_id = repo.full_name, str(repo.id)
    row = ChatConversation(
        id=str(uuid4()),
        owner_id=user["user_id"],
        title=body.title,
        repository=repository,
        repository_id=repository_id,
        mcp_reads_enabled=body.mcp_reads_enabled,
    )
    db.add(row)
    await db.flush()
    result = _conversation(row)
    await db.commit()
    return result


@router.get(
    "/conversations/{conversation_id}", response_model=ChatConversationDetailResponse
)
async def conversation(
    conversation_id: UUID,
    offset: int = Query(default=0, ge=0, le=100_000),
    q: str = Query(default="", max_length=200),
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(require_api_auth),
):
    try:
        row = await chat_service.get_conversation(
            db, str(conversation_id), user["user_id"]
        )
    except chat_service.ChatError as exc:
        raise HTTPException(exc.status, exc.code) from exc
    statement = select(ChatTurn).where(ChatTurn.conversation_id == row.id)
    if q := q.strip():
        statement = statement.where(chat_service.turn_history_matches(db, q))
    from sqlalchemy.orm import defer

    turns = (
        await db.scalars(
            statement.options(defer(ChatTurn.image))
            .order_by(ChatTurn.created_at.desc(), ChatTurn.id.desc())
            .offset(offset)
            .limit(51)
        )
    ).all()
    actions = (
        await db.scalars(
            select(ChatAction)
            .where(ChatAction.turn_id.in_([turn.id for turn in turns[:50]]))
            .order_by(ChatAction.created_at, ChatAction.id)
        )
    ).all()
    guidance = await chat_followups.delivered_guidance(
        db, [turn.id for turn in turns[:50]]
    )
    summary = _conversation(row)
    running_runtime: ChatRuntime | None = None
    running_model_option_id: str | None = None
    active_pi_approval: ActivePiApproval | None = None
    if summary["running"]:
        running = (
            await db.execute(
                select(
                    ChatTurn.id,
                    ChatTurn.codex_image_digest,
                    ChatTurn.runtime_pin,
                    ChatTurn.approval_mode,
                    ChatTurn.runtime_model_option_id,
                ).where(
                    ChatTurn.id == row.active_turn_id,
                    ChatTurn.conversation_id == row.id,
                    ChatTurn.status == "running",
                )
            )
        ).one_or_none()
        if running is not None:
            (
                turn_id,
                codex_image_digest,
                runtime_pin,
                approval_mode,
                running_model_option_id,
            ) = running
            running_runtime = chat_runtime(codex_image_digest, runtime_pin)
            if running_runtime == "pi":
                active_pi_approval = {
                    "turn_id": turn_id,
                    "approval_mode": approval_mode,
                }
    return {
        **summary,
        "running_runtime": running_runtime,
        "running_model_option_id": running_model_option_id,
        "active_pi_approval": active_pi_approval,
        "mcp_reads_granted": not row.archived_at
        and await chat_mcp_reads_granted(
            user_id=row.owner_id,
            repository=row.repository,
            repository_id=row.repository_id,
        ),
        "turns": [
            {**_turn(turn, row), "guidance": guidance.get(turn.id, [])}
            for turn in reversed(turns[:50])
        ],
        "actions": [_action(action, row) for action in actions],
        "next": offset + 50 if len(turns) > 50 else None,
    }


@router.patch(
    "/conversations/{conversation_id}", dependencies=[Depends(require_csrf_header)]
)
async def edit_conversation(
    conversation_id: UUID,
    body: EditConversation,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(require_api_auth),
):
    try:
        await chat_service.update_conversation(
            db,
            str(conversation_id),
            user["user_id"],
            title=body.title,
            archived=body.archived,
            mcp_reads_enabled=body.mcp_reads_enabled,
        )
    except chat_service.ChatError as exc:
        raise HTTPException(exc.status, exc.code) from exc
    return {"success": True}


@router.delete(
    "/conversations/{conversation_id}", dependencies=[Depends(require_csrf_header)]
)
async def delete_conversation(
    conversation_id: UUID,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(require_api_auth),
):
    try:
        await chat_service.update_conversation(
            db, str(conversation_id), user["user_id"], delete=True
        )
    except chat_service.ChatError as exc:
        raise HTTPException(exc.status, exc.code) from exc
    return {"success": True}


@router.post(
    "/conversations/{conversation_id}/turns",
    dependencies=[Depends(require_csrf_header)],
)
async def send_turn(
    conversation_id: UUID,
    body: SendTurn,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(require_api_auth),
):
    try:
        admission = await chat_service.admit_turn(
            db,
            conversation_id=str(conversation_id),
            user=user,
            request_id=str(body.request_id),
            message=body.message,
            image=body.image,
            image_mime_type=body.image_mime_type,
            model_option_id=body.model_option_id,
            reasoning_effort=body.reasoning_effort,
            approval_mode=body.approval_mode,
            runtime_backend=body.runtime_backend,
            native_text_route=_native_text_route(request, body.runtime_backend),
        )
    except chat_service.ChatError as exc:
        raise HTTPException(exc.status, exc.code) from exc

    return _ChatTurnStream(admission)


@router.patch(
    "/conversations/{conversation_id}/turns/{turn_id}/approval",
    dependencies=[Depends(require_csrf_header)],
)
async def edit_turn_approval(
    conversation_id: UUID,
    turn_id: UUID,
    body: EditTurnApproval,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(require_api_auth),
) -> ActivePiApproval:
    try:
        await chat_service.set_pi_turn_approval(
            db, str(conversation_id), str(turn_id), user["user_id"], body.approval_mode
        )
    except chat_service.ChatError as exc:
        raise HTTPException(exc.status, exc.code) from exc
    return {"turn_id": str(turn_id), "approval_mode": body.approval_mode}


async def _codex_read_only_routes(db, request, conversation_id, user):
    current = await chat_service.get_conversation(db, conversation_id, user["user_id"])
    return await chat_codex_read_only.routes_for_conversation(
        current,
        user["sub"],
        getattr(request.app.state, "codex_enrollment", None),
        getattr(request.app.state, "runtime_host_registry", None),
    )


@router.get("/conversations/{conversation_id}/codex-read-only")
async def codex_read_only_options(
    conversation_id: UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(require_api_auth),
) -> CodexReadOnlyOptions:
    try:
        routes = await _codex_read_only_routes(db, request, str(conversation_id), user)
    except chat_service.ChatError as exc:
        raise HTTPException(exc.status, exc.code) from exc
    return CodexReadOnlyOptions(
        available=bool(routes),
        models=[
            NativeChatModel(
                id=chat_service.chat_model_option_id(route.candidate),
                label=route.candidate.model.display_name
                or route.candidate.model.model_id,
                provider=route.candidate.provider.label,
            )
            for route in routes
        ],
    )


@router.post(
    "/conversations/{conversation_id}/codex-read-only/turns",
    dependencies=[Depends(require_csrf_header)],
)
async def send_codex_read_only_turn(
    conversation_id: UUID,
    body: SendCodexReadOnlyTurn,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(require_api_auth),
):
    try:
        conversation_id = str(conversation_id)
        routes = await _codex_read_only_routes(db, request, conversation_id, user)
        admission = await chat_service.admit_turn(
            db,
            conversation_id=conversation_id,
            user=user,
            request_id=str(body.request_id),
            message=body.message,
            model_option_id=body.model_option_id,
            codex_routes=routes,
        )
    except chat_service.ChatError as exc:
        raise HTTPException(exc.status, exc.code) from exc

    return _ChatTurnStream(admission)


@router.post(
    "/conversations/{conversation_id}/followups",
    status_code=202,
    response_model=FollowupView,
    dependencies=[Depends(require_csrf_header)],
)
async def add_followup(
    conversation_id: UUID,
    body: FollowupInput,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(require_api_auth),
):
    try:
        return await chat_followups.enqueue(
            db,
            conversation_id=str(conversation_id),
            owner_id=user["user_id"],
            request_id=str(body.request_id),
            message=body.message,
            delivery=body.delivery,
            model_option_id=body.model_option_id,
            reasoning_effort=body.reasoning_effort,
            approval_mode=body.approval_mode,
            runtime_backend=body.runtime_backend,
        )
    except chat_service.ChatError as exc:
        raise HTTPException(exc.status, exc.code) from exc


@router.get("/conversations/{conversation_id}/followups", response_model=FollowupsView)
async def list_followups(
    conversation_id: UUID,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(require_api_auth),
):
    try:
        items = await chat_followups.list_pending(
            db, str(conversation_id), user["user_id"]
        )
    except chat_service.ChatError as exc:
        raise HTTPException(exc.status, exc.code) from exc
    return {"items": items}


@router.post(
    "/conversations/{conversation_id}/followups/{followup_id}/start",
    dependencies=[Depends(require_csrf_header)],
)
async def start_followup(
    conversation_id: UUID,
    followup_id: UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(require_api_auth),
):
    try:
        admission = await chat_followups.start_queued(
            db,
            str(conversation_id),
            str(followup_id),
            user,
            native_text_routes={
                "opencode": _native_text_route(request, "opencode"),
                "claude_code": _native_text_route(request, "claude_code"),
            },
        )
    except chat_service.ChatError as exc:
        raise HTTPException(exc.status, exc.code) from exc
    return _ChatTurnStream(admission)


@router.delete(
    "/conversations/{conversation_id}/followups/{followup_id}",
    status_code=204,
    dependencies=[Depends(require_csrf_header)],
)
async def cancel_followup(
    conversation_id: UUID,
    followup_id: UUID,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(require_api_auth),
):
    try:
        await chat_followups.cancel_pending(
            db, str(conversation_id), str(followup_id), user["user_id"]
        )
    except chat_service.ChatError as exc:
        raise HTTPException(exc.status, exc.code) from exc
    return Response(status_code=204)


@router.get("/conversations/{conversation_id}/turns/{turn_id}/image")
async def turn_image(
    conversation_id: UUID,
    turn_id: UUID,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(require_api_auth),
):
    try:
        await chat_service.get_conversation(db, str(conversation_id), user["user_id"])
    except chat_service.ChatError as exc:
        raise HTTPException(exc.status, exc.code) from exc
    row = await db.scalar(
        select(ChatTurn).where(
            ChatTurn.id == str(turn_id),
            ChatTurn.conversation_id == str(conversation_id),
        )
    )
    if row is None or not row.image:
        raise HTTPException(404, "chat_attachment_missing")
    return Response(
        base64.b64decode(row.image),
        media_type=row.image_mime_type,
        headers={"X-Content-Type-Options": "nosniff"},
    )


@router.post(
    "/conversations/{conversation_id}/actions/{action_id}",
    dependencies=[Depends(require_csrf_header)],
)
async def decide(
    conversation_id: UUID,
    action_id: UUID,
    body: DecideAction,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(require_api_auth),
):
    try:
        return await chat_service.decide_action(
            db,
            conversation_id=str(conversation_id),
            action_id=str(action_id),
            user=user,
            approve=body.approve,
        )
    except chat_tools.RepositoryAccessError as exc:
        raise HTTPException(403, str(exc)) from exc
    except chat_service.ChatError as exc:
        raise HTTPException(exc.status, exc.code) from exc
