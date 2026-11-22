"""Deliver the existing Agent guidance queue through a verified live Codex turn."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING
from uuid import NAMESPACE_URL, uuid5

from loguru import logger
from sqlalchemy import select, update

from backend.core.ai_protocol.errors import ReviewCancelledError
from backend.models import database
from backend.models.agent_team_models import AgentTeamTask, AgentTeamUserPrompt

if TYPE_CHECKING:
    from backend.services.agent_team.conversation_checkpoint import (
        ConversationCheckpointService,
    )
    from backend.services.codex_app_server import CodexAppServerSession


async def _claim_prompt(
    checkpoint: ConversationCheckpointService,
    session_id: int,
    thread_id: str,
    turn_id: str,
) -> tuple[int, str] | None:
    admission = checkpoint.native_admission
    async with database.async_session() as db:
        prompt = await db.scalar(
            select(AgentTeamUserPrompt)
            .where(
                AgentTeamUserPrompt.task_id == checkpoint.task_id,
                AgentTeamUserPrompt.status == "pending",
            )
            .order_by(AgentTeamUserPrompt.created_at, AgentTeamUserPrompt.id)
            .limit(1)
        )
        if prompt is None:
            return None

        task = await db.get(AgentTeamTask, checkpoint.task_id, with_for_update=True)
        binding = await checkpoint.active_workspace_binding(
            db, task, backend="codex_app_server"
        )
        if (
            admission is None
            or binding is None
            or binding["checkpoint_session_id"] != session_id
            or binding["ownership_token"] != admission.ownership.token
            or binding["native_session_id"] != thread_id
            or binding["native_turn_id"] != turn_id
        ):
            raise ReviewCancelledError("Native guidance does not own the active turn")
        claimed = await db.execute(
            update(AgentTeamUserPrompt)
            .where(
                AgentTeamUserPrompt.id == prompt.id,
                AgentTeamUserPrompt.status == "pending",
            )
            .values(status="sending")
        )
        if claimed.rowcount != 1:
            return None
        payload = prompt.id, prompt.content
        await db.commit()
        return payload


async def _settle_unsent(task_id: int, prompt_id: int, status: str) -> None:
    async with database.async_session() as db:
        await db.execute(
            update(AgentTeamUserPrompt)
            .where(
                AgentTeamUserPrompt.id == prompt_id,
                AgentTeamUserPrompt.task_id == task_id,
                AgentTeamUserPrompt.status == "sending",
            )
            .values(status=status)
        )
        await db.commit()


async def deliver_guidance(
    checkpoint: ConversationCheckpointService,
    session_id: int,
    native: CodexAppServerSession,
    thread_id: str,
    turn_id: str,
    allowed: Callable[[], Awaitable[bool]],
) -> None:
    while native.workspace_turn_active:
        if not native.workspace_can_steer:
            await asyncio.sleep(0.25)
            continue
        if not await allowed():
            return
        prompt = await _claim_prompt(checkpoint, session_id, thread_id, turn_id)
        if prompt is None:
            await asyncio.sleep(0.25)
            continue
        prompt_id, text = prompt
        message_id = uuid5(
            NAMESPACE_URL, f"sakura:agent-guidance:{checkpoint.task_id}:{prompt_id}"
        ).hex
        undelivered = "unconfirmed"
        try:
            acknowledged = await native.steer_workspace_turn(text, message_id)
            if acknowledged:
                await checkpoint.append_guidance_message(
                    session_id,
                    {
                        "role": "user",
                        "content": text,
                        "metadata": {"guidance_ids": [prompt_id]},
                    },
                    (prompt_id,),
                    prompt_status="sending",
                )
                undelivered = None
            elif acknowledged is None:
                undelivered = "pending"
        finally:
            # A matching ACK moves the row to consumed before this conditional write.
            try:
                if undelivered is not None:
                    await _settle_unsent(checkpoint.task_id, prompt_id, undelivered)
            except Exception:
                logger.opt(exception=True).warning(
                    "Could not settle Codex guidance {}", prompt_id
                )
