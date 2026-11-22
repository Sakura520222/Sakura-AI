"""Persist decisions for the live native file request of a Cloud Task."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Awaitable, Callable
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Literal
from uuid import NAMESPACE_URL, uuid5

from loguru import logger
from pydantic import BaseModel, ConfigDict, ValidationError
from sqlalchemy import select, update

from backend.core.ai_protocol.errors import ReviewCancelledError
from backend.core.log_sanitizer import sanitize_text
from backend.core.time_service import now_utc
from backend.models import database
from backend.models.agent_team_models import AgentTeamTask, AgentTeamToolCall
from backend.services.agent_team.conversation_checkpoint import (
    ConversationCheckpointService,
    RuntimeBindingConflict,
)
from backend.services.codex_workspace_approval import (
    CodexApprovalDecision,
    CodexWorkspaceApproval,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


_TOOL = "codex_file_approval"
_WAITING = "awaiting_approval"
_DECISIONS = {
    "approved": CodexApprovalDecision.ACCEPT,
    "declined": CodexApprovalDecision.DECLINE,
    "cancelled": CodexApprovalDecision.CANCEL,
}


class CodexFilePreview(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str
    kind: Literal["add", "delete", "update"]
    move_path: str | None = None
    diff: str


class CodexApprovalPreview(BaseModel):
    model_config = ConfigDict(extra="forbid")

    files: list[CodexFilePreview]
    decisions: tuple[CodexApprovalDecision, ...]
    limited_preview: bool


class CodexPendingApproval(CodexApprovalPreview):
    id: int


class _ApprovalRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    binding_digest: str
    preview: CodexApprovalPreview


class CodexApprovalConflict(RuntimeError):
    """The native request cannot receive this decision."""


def _relative(path: str) -> str:
    value = PurePosixPath(path)
    if value.is_absolute():
        value = value.relative_to("/workspace")
    return sanitize_text(value.as_posix())


def _preview(request: CodexWorkspaceApproval) -> CodexApprovalPreview:
    files = []
    remaining = 32 * 1024
    limited = len(request.effect.changes) > 32
    for change in request.effect.changes[:32]:
        diff = sanitize_text(change.diff)[:remaining]
        remaining -= len(diff)
        limited |= diff != change.diff
        files.append(
            CodexFilePreview(
                path=_relative(change.path),
                kind=change.kind,
                move_path=_relative(change.move_path) if change.move_path else None,
                diff=diff,
            )
        )
    return CodexApprovalPreview(
        files=files, decisions=request.decisions, limited_preview=limited
    )


def _digest(binding: dict) -> str:
    return hashlib.sha256(json.dumps(binding, sort_keys=True).encode()).hexdigest()


def _record(row: AgentTeamToolCall | None, binding: dict) -> _ApprovalRecord | None:
    if (
        row is None
        or row.name != _TOOL
        or row.session_id != binding["checkpoint_session_id"]
        or not isinstance(row.arguments_json, str)
    ):
        return None
    try:
        record = _ApprovalRecord.model_validate_json(row.arguments_json)
    except ValidationError:
        return None
    return record if record.binding_digest == _digest(binding) else None


async def pending_approval(
    db: AsyncSession, task: AgentTeamTask
) -> CodexPendingApproval | None:
    binding = await ConversationCheckpointService.active_codex_workspace_binding(
        db, task
    )
    if binding is None:
        return None
    row = await db.scalar(
        select(AgentTeamToolCall)
        .where(
            AgentTeamToolCall.session_id == binding["checkpoint_session_id"],
            AgentTeamToolCall.name == _TOOL,
            AgentTeamToolCall.status == _WAITING,
        )
        .order_by(AgentTeamToolCall.id.desc())
        .limit(1)
    )
    record = _record(row, binding)
    return (
        CodexPendingApproval(id=row.id, **record.preview.model_dump())
        if record
        else None
    )


async def approved_file_additions(
    db: AsyncSession, binding: dict
) -> dict[str, bytes] | None:
    """Recover exact additions from complete, accepted native approval previews."""
    rows = await db.scalars(
        select(AgentTeamToolCall).where(
            AgentTeamToolCall.session_id == binding["checkpoint_session_id"],
            AgentTeamToolCall.name == _TOOL,
        )
    )
    additions: dict[str, bytes] = {}
    for row in rows:
        record = _record(row, binding)
        if (
            record is None
            or record.preview.limited_preview
            or row.status != "approved"
            or row.result_message_id is None
        ):
            return None
        for change in record.preview.files:
            if change.kind != "add" or change.move_path or change.path in additions:
                return None
            additions[change.path] = change.diff.encode()
    return additions or None


async def decide_approval(
    db: AsyncSession,
    task: AgentTeamTask,
    approval_id: int,
    decision: CodexApprovalDecision,
    actor_id: int,
) -> None:
    binding = await ConversationCheckpointService.active_codex_workspace_binding(
        db, task
    )
    if binding is None:
        raise CodexApprovalConflict
    row = await db.get(
        AgentTeamToolCall, approval_id, with_for_update=True, populate_existing=True
    )
    record = _record(row, binding)
    if record is None or decision not in record.preview.decisions:
        raise CodexApprovalConflict
    if row.status != _WAITING:
        if _DECISIONS.get(row.status) is decision and row.result_message_id is not None:
            return
        raise CodexApprovalConflict

    updated = await db.execute(
        update(AgentTeamToolCall)
        .where(
            AgentTeamToolCall.id == approval_id, AgentTeamToolCall.status == _WAITING
        )
        .values(
            status=next(
                state for state, value in _DECISIONS.items() if value is decision
            ),
            completed_at=now_utc(),
        )
    )
    if updated.rowcount != 1:
        raise CodexApprovalConflict
    audit = await ConversationCheckpointService(task.id).append_message_in_session(
        db,
        row.session_id,
        {
            "role": "audit",
            "content": "",
            "metadata": {
                "harness_event": {
                    "kind": "codex_file_approval_decided",
                    "approval_id": approval_id,
                    "decision": decision.value,
                    "actor_id": actor_id,
                }
            },
        },
        publish_event=False,
    )
    row.result_message_id = audit.id
    await db.commit()


async def await_approval(
    checkpoint: ConversationCheckpointService,
    session_id: int,
    request: CodexWorkspaceApproval,
    allowed: Callable[[], Awaitable[bool]],
) -> CodexApprovalDecision:
    admission = checkpoint.native_admission
    if admission is None or request.effect.kind != "fileChange" or not await allowed():
        raise ReviewCancelledError("Native file approval is outside the active task")
    async with database.async_session() as db:
        task = await db.get(AgentTeamTask, checkpoint.task_id, with_for_update=True)
        binding = await checkpoint.active_codex_workspace_binding(db, task)
        if (
            binding is None
            or binding["checkpoint_session_id"] != session_id
            or binding["ownership_token"] != admission.ownership.token
            or binding["native_session_id"] != request.thread_id
            or binding["native_turn_id"] != request.turn_id
        ):
            raise ReviewCancelledError(
                "Native file approval is outside the active turn"
            )
        digest = _digest(binding)
        call_id = uuid5(
            NAMESPACE_URL,
            json.dumps([digest, request.request_id, request.effect.item_id]),
        ).hex
        if (
            await db.scalar(
                select(AgentTeamToolCall.id).where(
                    AgentTeamToolCall.session_id == session_id,
                    AgentTeamToolCall.tool_call_id == call_id,
                )
            )
            is not None
        ):
            raise RuntimeBindingConflict("Duplicate native file approval")
        message = await checkpoint.append_message_in_session(
            db,
            session_id,
            {
                "role": "audit",
                "content": "",
                "metadata": {"harness_event": {"kind": _TOOL}},
            },
            publish_event=False,
        )
        record = _ApprovalRecord(binding_digest=digest, preview=_preview(request))
        row = AgentTeamToolCall(
            session_id=session_id,
            assistant_message_id=message.id,
            tool_call_id=call_id,
            name=_TOOL,
            arguments_json=record.model_dump_json(),
            status=_WAITING,
            started_at=now_utc(),
        )
        db.add(row)
        await db.flush()
        approval_id = row.id
        await db.commit()
    try:
        while await allowed():
            async with database.async_session() as db:
                binding = await checkpoint.active_codex_workspace_binding(
                    db, await db.get(AgentTeamTask, checkpoint.task_id)
                )
                if binding is None or _digest(binding) != digest:
                    break
                row = await db.get(AgentTeamToolCall, approval_id)
                if _record(row, binding) is None:
                    break
                if row.result_message_id is not None and row.status in _DECISIONS:
                    return _DECISIONS[row.status]
                if row.status != _WAITING:
                    break
            await asyncio.sleep(0.25)
        raise ReviewCancelledError("Native file approval is no longer active")
    finally:
        try:
            async with database.async_session() as db:
                await db.execute(
                    update(AgentTeamToolCall)
                    .where(
                        AgentTeamToolCall.id == approval_id,
                        AgentTeamToolCall.status == _WAITING,
                    )
                    .values(status="expired", completed_at=now_utc())
                )
                await db.commit()
        except Exception:
            logger.opt(exception=True).warning(
                "Could not expire native approval {}", approval_id
            )
