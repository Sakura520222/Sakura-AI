"""Use Pi's pre-tool permission hook for an admitted cloud workspace action."""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Literal
from uuid import NAMESPACE_URL, uuid5

from loguru import logger
from pydantic import BaseModel, ConfigDict

from backend.core.ai_protocol.errors import ReviewCancelledError
from backend.core.ai_protocol.gemini_continuation import gemini_chat_turn
from backend.core.log_context import log_context
from backend.models import database
from backend.models.agent_team_models import AgentTeamTask
from backend.services.agent_team.codex_approval import await_pi_approval
from backend.services.agent_team.conversation_checkpoint import (
    ConversationCheckpointService,
    RuntimeBindingConflict,
)
from backend.services.ai_reviewer.api_client import AIApiClient
from backend.services.approval_review import ActionReview, ApprovalMode, review_action
from backend.services.codex_workspace_approval import CodexApprovalDecision


class CloudPiRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    backend: Literal["pi"] = "pi"
    approval_mode: ApprovalMode


async def approve_pi_tool(
    *,
    checkpoint: ConversationCheckpointService,
    session_id: int,
    workspace_identity: Callable[[], str],
    mode: Literal["ask", "auto"],
    client: AIApiClient,
    role: str,
    call_id: str,
    name: str,
    arguments: dict,
    guidance: list[str],
    audit: Callable[[dict], Awaitable[None]],
    cancel_event: asyncio.Event | None,
) -> str | None:
    """Return a safe refusal code or admit just this tool invocation."""
    from backend.services.agent_team.cloud_tasks import (
        CloudTaskError,
        load_cloud_runtime,
        require_cloud_task_scope,
    )

    async def active() -> bool:
        return cancel_event is None or not cancel_event.is_set()

    async def verify_authority() -> AgentTeamTask:
        if not await active():
            raise asyncio.CancelledError
        admission = checkpoint.native_admission
        async with database.async_session() as db:
            task = await db.get(AgentTeamTask, checkpoint.task_id)
            binding = await checkpoint.active_workspace_binding(db, task, backend="pi")
            selection = (
                load_cloud_runtime(task.ai_config_snapshot)
                if task is not None
                else None
            )
            if (
                task is None
                or admission is None
                or binding is None
                or binding["checkpoint_session_id"] != session_id
                or binding["ownership_token"] != admission.ownership.token
                or binding["workspace_identity"] != workspace_identity()
                or not isinstance(selection, CloudPiRequest)
                or selection.approval_mode != mode
            ):
                raise RuntimeBindingConflict(
                    "Pi approval is outside the active workspace"
                )
        try:
            await require_cloud_task_scope(task)
        except CloudTaskError as exc:
            raise RuntimeBindingConflict(
                "Pi approval lost its repository scope"
            ) from exc
        return task

    task = await verify_authority()
    verdict = None
    if mode == "auto":
        action_id = uuid5(
            NAMESPACE_URL,
            f"sakura:pi-review:{task.id}:{task.execution_round}:{session_id}:{call_id}",
        ).hex
        try:
            with log_context(tool_call_id=call_id), gemini_chat_turn():
                verdict = await review_action(
                    client,
                    action_id=action_id,
                    repository=task.repo_full_name,
                    name=name,
                    arguments=arguments,
                    user_requests=[task.summary or task.title, *guidance],
                    role=role,
                    cancel_event=cancel_event,
                )
        except ReviewCancelledError:
            raise asyncio.CancelledError from None
        except Exception as exc:
            logger.warning("Pi action review unavailable: type={}", type(exc).__name__)
            await audit(
                {
                    "kind": "pi_action_review",
                    "tool_call_id": call_id,
                    "verdict": "unavailable",
                }
            )
            return "PI_APPROVAL_REVIEW_UNAVAILABLE"
        await verify_authority()
        await audit(
            {
                "kind": "pi_action_review",
                "tool_call_id": call_id,
                "verdict": verdict.value,
            }
        )
        if verdict == ActionReview.ALLOW:
            return None

    try:
        decision = await await_pi_approval(
            checkpoint,
            session_id,
            call_id=call_id,
            name=name,
            arguments=arguments,
            reason=verdict,
            allowed=active,
        )
    except ReviewCancelledError:
        raise asyncio.CancelledError from None
    if decision == CodexApprovalDecision.CANCEL:
        if cancel_event is not None:
            cancel_event.set()
        raise asyncio.CancelledError
    if decision != CodexApprovalDecision.ACCEPT:
        return "PI_APPROVAL_DECLINED"
    await verify_authority()
    return None
