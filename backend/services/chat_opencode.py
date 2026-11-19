"""OpenCode text conversations through the shared Chat admission and billing lane."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING

import httpx
from sqlalchemy import update

from backend.core.ai_protocol.errors import ReviewCancelledError
from backend.core.ai_protocol.models import ResolvedModel
from backend.core.ai_protocol.role_config import ROLE_MAIN, resolve_role_from_config
from backend.models import database
from backend.models.chat_models import ChatTurn
from backend.services.agent_team.sandbox_client import SandboxExecutionRunner
from backend.services.agent_team.workspace_service import AgentTeamWorkspaceService
from backend.services.chat_execution_scope import active_chat_turn
from backend.services.opencode_acp_contract import OpenCodeError
from backend.services.opencode_deployment import AppOpenCodeEnrollment
from backend.services.runtime_catalog import (
    ArtifactIdentity,
    CatalogError,
    RuntimeHostRegistry,
    RuntimePin,
    pin_active_runtime,
    preview_active_runtime,
    resolve_pinned_runtime,
)
from backend.services.service_execution_capacity import (
    current_service_execution_ownership,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from backend.services.chat_service import TurnAdmission


_PROMPT_WIRE_BYTES = 60 * 1024


@dataclass(frozen=True, slots=True)
class OpenCodeChatRoute:
    enrollment: AppOpenCodeEnrollment = field(repr=False)
    registry: RuntimeHostRegistry = field(repr=False)

    def admits(self, identity: ArtifactIdentity) -> bool:
        policy = self.enrollment.policy
        _, separator, manifest = policy.image_digest.partition("@")
        return bool(
            separator
            and identity.backend == "opencode"
            and identity.digest == manifest
            and policy.admits(
                image_digest=policy.image_digest, model_id=policy.model_id
            )
        )

    async def candidates(self) -> tuple[ResolvedModel, ...]:
        role = await resolve_role_from_config(ROLE_MAIN)
        return tuple(
            candidate
            for candidate in (role.candidates if role else ())
            if candidate.model.model_id == self.enrollment.policy.model_id
            and candidate.account_id
            and candidate.model.capabilities.chat
            and candidate.model.capabilities.streaming
            and candidate.model.capabilities.token_usage
            and 0
            < candidate.model.max_output_tokens
            <= candidate.model.context_window_tokens
        )


async def available_models(
    db: AsyncSession, route: OpenCodeChatRoute | None
) -> tuple[ArtifactIdentity | None, tuple[ResolvedModel, ...]]:
    if route is not None:
        try:
            _, identity = await preview_active_runtime(db, "opencode", route.registry)
        except CatalogError:
            return None, ()
        if route.admits(identity) and (candidates := await route.candidates()):
            return identity, candidates
    return None, ()


async def admit(
    db: AsyncSession, route: OpenCodeChatRoute | None, model_option_id: str | None
) -> tuple[RuntimePin, ResolvedModel]:
    from backend.services.chat_service import ChatError, chat_model_option_id

    if route is None:
        raise ChatError(503, "chat_opencode_unavailable")
    candidates = await route.candidates()
    if not candidates:
        raise ChatError(503, "chat_opencode_unavailable")
    candidate = next(
        (
            candidate
            for candidate in candidates
            if model_option_id is None
            or chat_model_option_id(candidate) == model_option_id
        ),
        None,
    )
    if candidate is None:
        raise ChatError(422, "chat_model_option_unavailable")
    try:
        pin = await pin_active_runtime(db, "opencode", route.registry)
    except CatalogError as exc:
        raise ChatError(503, "chat_opencode_unavailable") from exc
    if not route.admits(pin.identity):
        raise ChatError(503, "chat_opencode_unavailable")
    return pin, candidate


def _assemble_prompt(messages: list[dict]) -> str:
    from backend.services.chat_service import ChatError

    def render(context: list[dict]) -> str:
        return (
            "Answer the current user request. Earlier messages and memory are context.\n"
            + json.dumps(
                {"context": context, "request": messages[-1]["content"]},
                ensure_ascii=False,
                separators=(",", ":"),
            )
        )

    def fits(prompt: str) -> bool:
        return (
            len(json.dumps(prompt, ensure_ascii=False).encode()) <= _PROMPT_WIRE_BYTES
        )

    prompt = render([])
    if not fits(prompt):
        raise ChatError(422, "chat_opencode_message_too_long")
    context = []
    for message in reversed(messages[:-1]):
        shown = [message, *context]
        if fits(expanded := render(shown)):
            prompt = expanded
            context = shown
    return prompt


def validate_message(message: str) -> None:
    _assemble_prompt([{"content": message}])


async def _bind_native_turn(
    admission: TurnAdmission, *, workspace_key: str, session_id: str | None = None
) -> None:
    from backend.services.chat_service import get_conversation

    assert admission.runtime_pin is not None
    owner = current_service_execution_ownership("chat")
    async with database.async_session() as db:
        await get_conversation(
            db, admission.conversation_id, admission.user_id, locked=True
        )
        scope = active_chat_turn(admission.execution_scope, owner)
        pin = await db.scalar(
            scope.with_only_columns(ChatTurn.runtime_pin).with_for_update()
        )
        if pin != admission.runtime_pin.model_dump(mode="json"):
            raise ReviewCancelledError("OpenCode Chat runtime pin no longer matches")
        if session_id is None:
            match = ChatTurn.runtime_workspace_key.is_(None)
            values = {"runtime_workspace_key": workspace_key}
        else:
            match = (
                ChatTurn.runtime_workspace_key == workspace_key
            ) & ChatTurn.runtime_session_id.is_(None)
            values = {"runtime_session_id": session_id}
        result = await db.execute(
            update(ChatTurn).where(ChatTurn.id == admission.id, match).values(**values)
        )
        if result.rowcount != 1:
            raise ReviewCancelledError("OpenCode Chat native session no longer matches")
        await db.commit()


async def run_turn(
    admission: TurnAdmission,
    route: OpenCodeChatRoute,
    emit: Callable[[dict], Awaitable[None]],
    *,
    max_answer: int,
) -> tuple[str, str]:
    from backend.services.chat_service import ChatError, build_chat_context

    owner = current_service_execution_ownership("chat")
    pin, candidate = admission.runtime_pin, admission.model_candidate
    if owner is None or pin is None or candidate is None:
        raise ReviewCancelledError("OpenCode Chat turn has no execution owner")
    try:
        async with database.async_session() as db:
            identity = await resolve_pinned_runtime(db, pin, route.registry)
    except CatalogError as exc:
        raise ChatError(503, "chat_opencode_unavailable") from exc
    if not route.admits(identity) or candidate not in await route.candidates():
        raise ChatError(503, "chat_opencode_unavailable")

    history, _ = await build_chat_context(admission)
    prompt = _assemble_prompt(history)
    answer = ""

    async def on_text(delta: str) -> None:
        nonlocal answer
        if text := delta[: max_answer - len(answer)]:
            answer += text
            await emit({"type": "text", "text": text})

    workspaces = AgentTeamWorkspaceService()
    with TemporaryDirectory(
        prefix="opencode-chat-", dir=workspaces.base_dir
    ) as workspace:
        runner = SandboxExecutionRunner(
            workspace,
            workspaces,
            socket_path=route.enrollment.socket_path,
            socket_root=str(Path(route.enrollment.socket_path).parent),
            expected_runtime="docker",
        )
        await _bind_native_turn(admission, workspace_key=runner.workspace_key)

        async def on_session(session_id: str) -> None:
            await _bind_native_turn(
                admission, workspace_key=runner.workspace_key, session_id=session_id
            )

        control = route.enrollment.create_control(
            runner,
            owner=owner,
            candidate=candidate,
            chat=admission.execution_scope,
            runtime_pin=pin,
        )
        async with httpx.AsyncClient(trust_env=False) as provider:
            try:
                result = await control.run(
                    prompt,
                    provider_client=provider,
                    cancel_event=asyncio.Event(),
                    on_text=on_text,
                    on_session=on_session,
                )
            except OpenCodeError as exc:
                if str(exc) == "opencode_stream_idle":
                    raise ChatError(504, "chat_response_idle_timeout") from exc
                raise
    if result.stop_reason == "cancelled":
        raise ChatError(409, "chat_interrupted")
    finish = "length" if result.stop_reason == "max_tokens" else "stop"
    return answer, finish
