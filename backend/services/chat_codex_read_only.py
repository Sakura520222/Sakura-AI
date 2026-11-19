"""Explicit native Codex Chat capability for reading owned Cloud task evidence."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING

import httpx

from backend.core.ai_protocol.errors import ReviewCancelledError
from backend.core.ai_protocol.models import ProtocolFamily, ResolvedModel
from backend.core.ai_protocol.role_config import ROLE_MAIN, resolve_role_from_config
from backend.models import database
from backend.models.chat_models import ChatConversation, ChatTurn
from backend.services import chat_tools
from backend.services.agent_team.cloud_tasks import (
    CloudTaskError,
    read_owned_cloud_task,
)
from backend.services.agent_team.sandbox_client import SandboxExecutionRunner
from backend.services.agent_team.workspace_service import AgentTeamWorkspaceService
from backend.services.chat_execution_scope import active_chat_turn
from backend.services.service_execution_capacity import (
    current_service_execution_ownership,
)
from sandboxer.src.sakura_ai_sandboxer.codex_tool_policy import (
    CHAT_EVIDENCE_TOOL,
    CodexReadToolSpec,
)

if TYPE_CHECKING:
    from backend.services.chat_service import TurnAdmission
    from backend.services.codex_app_server import CodexReadOnlyCall
    from backend.services.codex_deployment import AppCodexEnrollment
    from backend.services.runtime_catalog import RuntimeHostRegistry


_TITLE = "cloud_task_evidence"
_DESCRIPTION, _ARGUMENTS = chat_tools.READ_TOOLS[_TITLE]
_ARGUMENT_SCHEMA = _ARGUMENTS.model_json_schema()
# Codex 0.170.0 emits the structural schema for dynamic tools. The shared
# argument validator below still enforces the bounds on the task number.
_TOOL = CodexReadToolSpec(
    name=CHAT_EVIDENCE_TOOL,
    description=_DESCRIPTION,
    input_schema={
        "type": _ARGUMENT_SCHEMA["type"],
        "properties": {
            name: {"type": fields["type"]}
            for name, fields in _ARGUMENT_SCHEMA["properties"].items()
        },
        "required": _ARGUMENT_SCHEMA["required"],
        "additionalProperties": _ARGUMENT_SCHEMA["additionalProperties"],
    },
)


@dataclass(frozen=True, slots=True)
class ReadOnlyRoute:
    enrollment: AppCodexEnrollment = field(repr=False)
    candidate: ResolvedModel = field(repr=False)
    repository: str
    repository_id: str

    @property
    def image_digest(self) -> str:
        return self.enrollment.policy.image_digest


async def _current_repository(repository: str, repository_id: str, username: str):
    current = await chat_tools.open_repository(repository, username)
    if (
        str(current.id) != repository_id
        or current.full_name.casefold() != repository.casefold()
    ):
        raise chat_tools.RepositoryAccessError("chat_repository_changed")
    return current


async def routes_for_conversation(
    conversation: ChatConversation,
    username: str,
    enrollment: AppCodexEnrollment | None,
    registry: RuntimeHostRegistry | None,
) -> tuple[ReadOnlyRoute, ...]:
    if (
        enrollment is None
        or registry is None
        or conversation.archived_at is not None
        or not (conversation.repository and conversation.repository_id)
    ):
        return ()
    policy = enrollment.policy
    if not policy.admits(
        image_digest=policy.image_digest,
        model_id=policy.model_id,
        read_tool_requested=True,
        chat_requested=True,
    ):
        return ()
    role = await resolve_role_from_config(ROLE_MAIN)
    candidates = (
        [
            candidate
            for candidate in role.candidates
            if _matches_model(candidate, policy.model_id)
        ]
        if role
        else []
    )
    if not candidates:
        return ()
    artifacts = await registry.diagnostics("codex_app_server")
    _, separator, manifest = policy.image_digest.partition("@")
    if not any(
        artifact.backend == "codex_app_server"
        and (
            artifact.manifest_digest == manifest
            if separator
            else artifact.manifest_digest is None
            and artifact.local_config_digest == policy.image_digest
        )
        for artifact in artifacts
    ):
        return ()
    try:
        await _current_repository(
            conversation.repository, conversation.repository_id, username
        )
    except chat_tools.RepositoryAccessError:
        return ()
    return tuple(
        ReadOnlyRoute(
            enrollment, candidate, conversation.repository, conversation.repository_id
        )
        for candidate in candidates
    )


def _matches_model(candidate: ResolvedModel, model_id: str) -> bool:
    caps = candidate.model.capabilities
    return (
        candidate.model.model_id == model_id
        and candidate.effective_protocol is ProtocolFamily.OPENAI_RESPONSES
        and bool(candidate.account_id)
        and caps.chat
        and caps.streaming
        and caps.tools
        and caps.token_usage
    )


async def _pin_workspace(
    admission: TurnAdmission, route: ReadOnlyRoute, key: str
) -> None:
    from backend.services.chat_service import get_conversation

    owner = current_service_execution_ownership("chat")
    async with database.async_session() as db:
        await get_conversation(
            db, admission.conversation_id, admission.user_id, locked=True
        )
        turn = await db.get(ChatTurn, admission.id, with_for_update=True)
        if (
            turn is None
            or turn.codex_workspace_key is not None
            or turn.codex_image_digest != route.image_digest
            or await db.scalar(active_chat_turn(admission.execution_scope, owner))
            is None
        ):
            raise ReviewCancelledError("Codex Chat turn no longer owns execution")
        turn.codex_workspace_key = key
        await db.commit()


async def run_turn(
    admission: TurnAdmission,
    route: ReadOnlyRoute,
    emit: Callable[[dict], Awaitable[None]],
    *,
    max_answer: int,
) -> tuple[str, str]:
    from backend.services.chat_service import ChatError, _record_tool

    owner = current_service_execution_ownership("chat")
    if owner is None:
        raise ReviewCancelledError("Codex Chat turn has no execution owner")
    await _current_repository(route.repository, route.repository_id, admission.username)
    answer = ""
    tool_completed = False

    async def emit_text(delta: str) -> None:
        nonlocal answer
        text = delta[: max_answer - len(answer)]
        if text:
            answer += text
            await emit({"type": "text", "text": text})

    async def execute(call: CodexReadOnlyCall) -> str:
        nonlocal tool_completed
        if tool_completed or call.tool != _TOOL.name:
            raise ChatError(409, "chat_codex_tool_unavailable")
        try:
            args = chat_tools.validate_arguments(_TITLE, call.arguments)
            current = await _current_repository(
                route.repository, route.repository_id, admission.username
            )
            async with database.async_session() as db:
                result = await read_owned_cloud_task(
                    db,
                    task_id=args["number"],
                    actor_id=admission.user_id,
                    username=admission.username,
                    repository=current.full_name,
                    evidence=True,
                )
            await _current_repository(
                route.repository, route.repository_id, admission.username
            )
        except CloudTaskError, chat_tools.RepositoryAccessError, ValueError:
            result = {"error": "tool_unavailable_or_denied"}
        tool_completed = True
        item = {
            "type": "tool",
            "name": _TITLE,
            "status": "failed" if "error" in result else "completed",
        }
        await _record_tool(admission, [item])
        await emit(item)
        return json.dumps(result, ensure_ascii=False)

    workspaces = AgentTeamWorkspaceService()
    with TemporaryDirectory(prefix="codex-chat-", dir=workspaces.base_dir) as workspace:
        runner = SandboxExecutionRunner(
            workspace,
            workspaces,
            socket_path=route.enrollment.socket_path,
            socket_root=str(Path(route.enrollment.socket_path).parent),
            expected_runtime="docker",
        )
        await _pin_workspace(admission, route, runner.workspace_key)
        control = route.enrollment.create_control(
            runner,
            owner=owner,
            candidate=route.candidate,
            chat=admission.execution_scope,
            read_tool=_TOOL,
        )
        async with httpx.AsyncClient(trust_env=False) as provider_client:
            result = await control.run_read_tool_turn(
                admission.messages[-1]["content"],
                provider_client=provider_client,
                execute=execute,
                on_delta=emit_text,
            )
    if result.status == "interrupted":
        raise ChatError(409, "chat_interrupted")
    if result.status != "completed" or not tool_completed:
        raise ChatError(502, "chat_generation_failed")
    return answer, "stop"
