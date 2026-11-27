"""Shared SQL proof of a currently owned Chat execution."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from sqlalchemy import and_, false, func, select

from backend.core.time_service import now_utc
from backend.models.chat_models import ChatConversation, ChatTurn
from backend.models.service_execution_models import ServiceExecutionOwnership
from backend.models.telegram_models import TelegramUser

if TYPE_CHECKING:
    from backend.services.service_execution_capacity import ExecutionOwnership

NativeTextBackend = Literal["opencode", "claude_code"]
ChatRuntime = Literal["pi", "codex_read_only", "opencode", "claude_code"]
ChatComposerRuntime = Literal["pi", "opencode", "claude_code"]


def chat_runtime(
    codex_image_digest: str | None, runtime_pin: dict | None
) -> ChatRuntime:
    if runtime_pin is not None:
        identity = runtime_pin.get("identity")
        if isinstance(identity, dict) and identity.get("backend") == "claude_code":
            return "claude_code"
        return "opencode"
    return "codex_read_only" if codex_image_digest else "pi"


@dataclass(frozen=True, slots=True)
class ChatExecutionScope:
    conversation_id: str
    turn_id: str
    user_id: int
    username: str
    repository: str | None
    repository_id: str | None
    approval_mode: str


def active_chat_turn(
    scope: ChatExecutionScope,
    ownership: ExecutionOwnership | None,
    *,
    pi_tools: bool = False,
):
    if (
        ownership is None
        or ownership.feature != "chat"
        or ownership.operation_id != scope.turn_id
    ):
        return select(ChatTurn.id).where(false())
    now = now_utc()
    return (
        select(ChatTurn.id)
        .join(ChatConversation, ChatConversation.id == ChatTurn.conversation_id)
        .join(TelegramUser, TelegramUser.id == ChatConversation.owner_id)
        .join(
            ServiceExecutionOwnership,
            ServiceExecutionOwnership.operation_id == ChatTurn.id,
        )
        .where(
            ChatTurn.id == scope.turn_id,
            ChatTurn.status == "running",
            and_(ChatTurn.codex_image_digest.is_(None), ChatTurn.runtime_pin.is_(None))
            if pi_tools
            else ChatTurn.approval_mode == scope.approval_mode,
            ChatConversation.id == scope.conversation_id,
            ChatConversation.owner_id == scope.user_id,
            ChatConversation.active_turn_id == scope.turn_id,
            ChatConversation.active_until > now,
            ChatConversation.repository == scope.repository,
            ChatConversation.repository_id == scope.repository_id,
            ChatConversation.archived_at.is_(None),
            ChatConversation.deleted_at.is_(None),
            TelegramUser.is_active.is_(True),
            func.lower(TelegramUser.github_username) == scope.username.casefold(),
            ServiceExecutionOwnership.feature == "chat",
            ServiceExecutionOwnership.token == ownership.token,
            ServiceExecutionOwnership.owner_id == ownership.owner_id,
            ServiceExecutionOwnership.user_id == scope.user_id,
            ServiceExecutionOwnership.state == "running",
            ServiceExecutionOwnership.expires_at > now,
        )
    )


async def native_chat_turn_is_live(
    scope: ChatExecutionScope,
    ownership: ExecutionOwnership,
    *,
    workspace_key: str,
    runtime_pin: dict,
    model_option_id: str,
    session_factory,
    require_session: bool = False,
    session_id: str | None = None,
) -> bool:
    if session_factory is None:
        return False
    statement = active_chat_turn(scope, ownership).where(
        ChatTurn.runtime_workspace_key == workspace_key,
        ChatTurn.runtime_model_option_id == model_option_id,
    ).with_only_columns(ChatTurn.runtime_pin)
    if session_id is not None:
        statement = statement.where(ChatTurn.runtime_session_id == session_id)
    elif require_session:
        statement = statement.where(ChatTurn.runtime_session_id.is_not(None))
    async with session_factory() as db:
        return await db.scalar(statement) == runtime_pin
