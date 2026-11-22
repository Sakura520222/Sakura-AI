"""Agent Team conversation checkpoint persistence."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any, Literal

from loguru import logger
from sqlalchemy import desc, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from backend.models import database as db_module
from backend.models.agent_team_models import (
    AgentTeamMessage,
    AgentTeamSession,
    AgentTeamSubagent,
    AgentTeamTask,
    AgentTeamToolCall,
    AgentTeamUsage,
    AgentTeamUserPrompt,
)
from backend.models.database import utc_now
from backend.models.service_execution_models import ServiceExecutionOwnership
from backend.services.runtime_catalog import RuntimePin
from backend.services.service_execution_capacity import ExecutionOwnership


@dataclass(frozen=True)
class ResumeCursor:
    """可恢复会话游标。"""

    session_id: int
    iteration_number: int
    role_name: str
    status: str


class RuntimeBindingConflict(RuntimeError):
    """The verified runtime cannot resume or supersede this checkpoint."""


_NATIVE_ID = re.compile(r"[A-Za-z0-9_.-]{1,128}")
_RUNTIME_VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.\-+]+)?")


@dataclass(frozen=True)
class NativeExecutionAdmission:
    execution_round: int
    resume_count: int
    workspace_path: str
    allow_new_round: bool
    ownership: ExecutionOwnership


class ConversationCheckpointService:
    """追加式保存和恢复 Agent messages。"""

    def __init__(
        self, task_id: int, *, native_admission: NativeExecutionAdmission | None = None
    ):
        self.task_id = task_id
        self.native_admission = native_admission

    async def bind_verified_runtime(
        self, session_id: int, evidence: dict[str, Any], workspace_identity: str
    ) -> None:
        """Verify the current task carrier and atomically bind the worker's hello."""
        if evidence.get("backend") != "pi":
            raise RuntimeBindingConflict(
                "An alternative Agent runtime requires an artifact pin"
            )
        await self._bind_runtime(session_id, evidence, workspace_identity, {})

    async def bind_native_turn(
        self,
        session_id: int,
        pin: RuntimePin,
        workspace_identity: str,
        *,
        native_session_id: str,
        native_turn_id: str,
    ) -> None:
        """Persist actual native IDs against the pinned artifact before accepting a decision."""
        if self.native_admission is None or not all(
            isinstance(value, str) and _NATIVE_ID.fullmatch(value)
            for value in (native_session_id, native_turn_id)
        ):
            raise RuntimeBindingConflict("Agent native execution admission is invalid")
        identity = pin.identity
        await self._bind_runtime(
            session_id,
            {
                "backend": identity.backend,
                "version": identity.version,
                "protocol": identity.protocol,
            },
            workspace_identity,
            {
                "runtime_pin": pin.model_dump(mode="json"),
                "native_session_id": native_session_id,
                "native_turn_id": native_turn_id,
            },
        )

    async def _bind_runtime(
        self,
        session_id: int,
        evidence: dict[str, Any],
        workspace_identity: str,
        native_identity: dict[str, Any],
    ) -> None:
        admission = self.native_admission
        if admission is None:
            return
        ownership = admission.ownership
        identity = {
            "backend": evidence["backend"],
            "version": evidence["version"],
            "protocol": evidence["protocol"],
            "workspace_identity": workspace_identity,
            **native_identity,
        }
        async with db_module.async_session() as db:
            # A conditional no-op UPDATE acquires the task write lock even on
            # SQLite. Queueing/resuming and competing binders use the same row.
            guard = await db.execute(
                update(AgentTeamTask)
                .where(
                    AgentTeamTask.id == self.task_id,
                    AgentTeamTask.execution_round == admission.execution_round,
                    AgentTeamTask.resume_count == admission.resume_count,
                    AgentTeamTask.workspace_path == admission.workspace_path,
                    AgentTeamTask.billing_operation_id == ownership.operation_id,
                    AgentTeamTask.status.in_(("editing", "iterating")),
                )
                .values(
                    execution_round=AgentTeamTask.execution_round,
                    updated_at=AgentTeamTask.updated_at,
                )
            )
            if guard.rowcount != 1:
                raise RuntimeBindingConflict("Agent task admission changed")
            if not await self._runtime_lease_live(
                db, ownership.token, ownership.operation_id
            ):
                raise RuntimeBindingConflict("Agent worker ownership is unavailable")

            control = await self._control_session(db)
            previous = self._parse_runtime_binding(control.result_payload)
            latest = await db.scalar(
                select(AgentTeamSession.id)
                .where(
                    AgentTeamSession.task_id == self.task_id,
                    AgentTeamSession.role_name == "agent",
                )
                .order_by(desc(AgentTeamSession.id))
                .limit(1)
            )
            if latest != session_id and (
                previous is None or previous["checkpoint_session_id"] != session_id
            ):
                raise RuntimeBindingConflict("Agent checkpoint is no longer current")

            if previous is not None:
                previous_round = previous["execution_round"]
                fresh_round = (
                    admission.allow_new_round
                    and previous_round < admission.execution_round
                )
                if previous_round > admission.execution_round or (
                    not fresh_round
                    and any(
                        previous.get(key) != value for key, value in identity.items()
                    )
                ):
                    raise RuntimeBindingConflict(
                        "Agent runtime or workspace binding is incompatible"
                    )
                previous_token = previous["ownership_token"]
                if previous_token != ownership.token and await self._runtime_lease_live(
                    db, previous_token, previous["operation_id"]
                ):
                    raise RuntimeBindingConflict(
                        "Another live worker owns the Agent runtime binding"
                    )

            binding = {
                "schema": 1,
                **identity,
                "execution_round": admission.execution_round,
                "resume_count": admission.resume_count,
                "checkpoint_session_id": session_id,
                "operation_id": ownership.operation_id,
                "ownership_token": ownership.token,
            }
            if binding == previous:
                return
            control.result_payload = json.dumps(binding, sort_keys=True)
            await self._append_control_event(
                db,
                control,
                {
                    **evidence,
                    "kind": "native_runtime_binding",
                    "workspace_identity": workspace_identity,
                    "execution_round": admission.execution_round,
                    "resume_count": admission.resume_count,
                    "checkpoint_session_id": session_id,
                },
            )
            await db.commit()

    @staticmethod
    def _parse_runtime_binding(raw: str | None) -> dict | None:
        if raw is None:
            return None
        try:
            binding = json.loads(raw)
            if (
                not isinstance(binding, dict)
                or binding.get("schema") != 1
                or any(
                    type(binding.get(key)) is not int or binding[key] < 0
                    for key in (
                        "execution_round",
                        "resume_count",
                        "checkpoint_session_id",
                    )
                )
                or any(
                    not isinstance(binding.get(key), str) or not binding[key]
                    for key in (
                        "backend",
                        "version",
                        "workspace_identity",
                        "ownership_token",
                        "operation_id",
                    )
                )
            ):
                raise ValueError
            if binding["backend"] == "pi":
                if type(binding.get("protocol")) is not int or binding["protocol"] <= 0:
                    raise ValueError
            else:
                pin = RuntimePin.model_validate(binding.get("runtime_pin"))
                if (
                    pin.identity.backend != binding["backend"]
                    or pin.identity.version != binding["version"]
                    or pin.identity.protocol != binding.get("protocol")
                    or not all(
                        isinstance(binding.get(key), str)
                        and _NATIVE_ID.fullmatch(binding[key])
                        for key in ("native_session_id", "native_turn_id")
                    )
                ):
                    raise ValueError
        except ValueError:
            raise RuntimeBindingConflict("Agent runtime binding is invalid") from None
        return binding

    @classmethod
    async def _load_runtime_binding(cls, db: AsyncSession, task_id: int) -> dict | None:
        result = await db.execute(
            select(AgentTeamSession.result_payload).where(
                AgentTeamSession.task_id == task_id,
                AgentTeamSession.role_name == "harness_control",
            )
        )
        return cls._parse_runtime_binding(result.scalar_one_or_none())

    @classmethod
    async def public_runtime_binding(
        cls, db: AsyncSession, task: AgentTeamTask
    ) -> dict | None:
        """Project only verified, display-safe fields from an authorized task."""
        try:
            binding = await cls._load_runtime_binding(db, task.id)
        except RuntimeBindingConflict:
            return None
        if (
            binding is None
            or len(binding["version"]) > 64
            or not _RUNTIME_VERSION.fullmatch(binding["version"])
            or binding["execution_round"] > task.execution_round
        ):
            return None
        current = (
            binding["execution_round"] == task.execution_round
            and binding["resume_count"] == task.resume_count
            and binding["operation_id"] == task.billing_operation_id
        )
        return {
            "backend": binding["backend"],
            "version": binding["version"],
            "protocol": binding["protocol"],
            "execution_round": binding["execution_round"],
            "state": "current" if current else "historical",
        }

    @classmethod
    async def active_workspace_binding(
        cls, db: AsyncSession, task: AgentTeamTask | None, *, backend: str
    ) -> dict | None:
        """Resolve the live worker and checkpoint behind a native control action."""
        if (
            task is None
            or task.source_type != "cloud"
            or task.status not in {"editing", "iterating"}
        ):
            return None
        try:
            binding = await cls._load_runtime_binding(db, task.id)
        except RuntimeBindingConflict:
            return None
        if (
            binding is None
            or binding["backend"] != backend
            or binding["execution_round"] != task.execution_round
            or binding["resume_count"] != task.resume_count
            or binding["operation_id"] != task.billing_operation_id
            or not await cls._runtime_lease_live(
                db, binding["ownership_token"], binding["operation_id"]
            )
        ):
            return None
        session = await db.get(AgentTeamSession, binding["checkpoint_session_id"])
        if (
            session is None
            or session.task_id != task.id
            or session.role_name != "agent"
            or session.status != "running"
        ):
            return None
        return binding

    @staticmethod
    async def _runtime_lease_live(
        db: AsyncSession, token: str, operation_id: str
    ) -> bool:
        return (
            await db.scalar(
                select(ServiceExecutionOwnership.token).where(
                    ServiceExecutionOwnership.token == token,
                    ServiceExecutionOwnership.operation_id == operation_id,
                    ServiceExecutionOwnership.feature == "agent",
                    ServiceExecutionOwnership.state == "running",
                    ServiceExecutionOwnership.expires_at > utc_now(),
                )
            )
            is not None
        )

    async def _control_session(self, db: AsyncSession) -> AgentTeamSession:
        rows = await db.execute(
            select(AgentTeamSession).where(
                AgentTeamSession.task_id == self.task_id,
                AgentTeamSession.role_name == "harness_control",
            )
        )
        control = rows.scalar_one_or_none()
        if control is None:
            control = AgentTeamSession(
                task_id=self.task_id,
                iteration_number=0,
                role_name="harness_control",
                status="completed",
            )
            db.add(control)
            await db.flush()
        return control

    async def _append_control_event(
        self, db: AsyncSession, control: AgentTeamSession, event: dict[str, Any]
    ) -> None:
        payload = {**event, "task_id": self.task_id, "session_id": control.id}
        await self.append_message_in_session(
            db,
            control.id,
            {"role": "audit", "content": "", "metadata": {"harness_event": payload}},
            publish_event=False,
        )
        control.completed_at = utc_now()

    async def record_control_event(self, event: dict[str, Any]) -> None:
        """Persist worker-only capability evidence outside model/resume history."""
        async with db_module.async_session() as db:
            task = await db.get(AgentTeamTask, self.task_id, with_for_update=True)
            if task is None:
                raise ValueError("control_audit_task_missing")
            control = await self._control_session(db)
            await self._append_control_event(db, control, event)
            await db.commit()

    async def record_usage(self, session_id: int, request_id: str, usage: Any) -> None:
        """Settle one runtime request exactly once, before executing its tools.

        The task lock serializes receipts from parent and child sessions. A
        failed commit leaves both the receipt and the counters unchanged;
        retrying an uncertain commit with the same request ID is safe.
        """
        from backend.core.config import get_settings
        from backend.services.ai_reviewer.token_tracker import TokenTracker
        from backend.services.ai_usage_service import extract_provider_usage

        counters = extract_provider_usage(usage)
        async with db_module.async_session() as db:
            task = await db.get(AgentTeamTask, self.task_id, with_for_update=True)
            agent_session = await db.get(AgentTeamSession, session_id)
            if (
                task is None
                or agent_session is None
                or agent_session.task_id != self.task_id
            ):
                raise ValueError("Usage session does not belong to task")
            previous = await db.get(AgentTeamUsage, request_id)
            if previous is not None:
                if (
                    previous.session_id != session_id
                    or previous.prompt_tokens != counters.input_tokens
                    or previous.completion_tokens != counters.output_tokens
                ):
                    raise ValueError("Usage receipt identity or counters changed")
                return
            db.add(
                AgentTeamUsage(
                    request_id=request_id,
                    session_id=session_id,
                    prompt_tokens=counters.input_tokens,
                    completion_tokens=counters.output_tokens,
                )
            )
            settings = get_settings()
            tracker = TokenTracker()
            tracker.add_tokens(task.prompt_tokens or 0, task.completion_tokens or 0)
            old_cost = tracker.calculate_cost(
                settings.review_price_per_1k_prompt,
                settings.review_price_per_1k_completion,
            )
            tracker.add_tokens(counters.input_tokens or 0, counters.output_tokens or 0)
            new_cost = tracker.calculate_cost(
                settings.review_price_per_1k_prompt,
                settings.review_price_per_1k_completion,
            )
            task.prompt_tokens = tracker.prompt_tokens
            task.completion_tokens = tracker.completion_tokens
            task.estimated_cost = (task.estimated_cost or 0) + new_cost - old_cost
            task.updated_at = utc_now()
            await db.commit()

    async def load_usage(self, session_id: int) -> tuple[int, int]:
        """Read durable usage for a session and its descendants, in any state."""
        async with db_module.async_session() as db:
            root = await db.get(AgentTeamSession, session_id)
            if root is None or root.task_id != self.task_id:
                raise ValueError("Usage session does not belong to task")
            links = (
                (
                    await db.execute(
                        select(AgentTeamSubagent)
                        .join(
                            AgentTeamSession,
                            AgentTeamSession.id == AgentTeamSubagent.session_id,
                        )
                        .where(AgentTeamSession.task_id == self.task_id)
                    )
                )
                .scalars()
                .all()
            )
            ids = {session_id}
            while (
                children := {
                    link.session_id for link in links if link.parent_session_id in ids
                }
                - ids
            ):
                ids.update(children)
            receipts = (
                (
                    await db.execute(
                        select(AgentTeamUsage).where(AgentTeamUsage.session_id.in_(ids))
                    )
                )
                .scalars()
                .all()
            )
            return (
                sum(row.prompt_tokens or 0 for row in receipts),
                sum(row.completion_tokens or 0 for row in receipts),
            )

    async def create_session(
        self,
        iteration_number: int,
        role_name: str,
        model: str | None = None,
        resume_index: int = 0,
    ) -> AgentTeamSession:
        async with db_module.async_session() as session:
            agent_session = AgentTeamSession(
                task_id=self.task_id,
                iteration_number=iteration_number,
                role_name=role_name,
                resume_index=resume_index,
                status="running",
                model=model,
            )
            session.add(agent_session)
            await session.commit()
            await session.refresh(agent_session)

        await _publish(
            "agent:session_started",
            {
                "task_id": self.task_id,
                "session_id": agent_session.id,
                "iteration": iteration_number,
                "role_name": role_name,
            },
        )
        return agent_session

    async def create_session_from_history(
        self,
        iteration_number: int,
        messages: list[dict[str, Any]],
        tool_states: dict[str, dict[str, Any]],
        resume_index: int = 0,
    ) -> AgentTeamSession:
        """Publish a migrated session only after its entire ledger is durable.

        Session creation, message copying, result links and original call states
        share one transaction. A cancellation/crash before commit leaves the
        original session as the latest cursor; after commit the new session has
        all recovery evidence. In particular, a copied assistant can never
        expose a completed or uncertain mutation as a runnable pending call.
        """
        async with db_module.async_session() as session:
            agent_session = AgentTeamSession(
                task_id=self.task_id,
                iteration_number=iteration_number,
                role_name="agent",
                resume_index=resume_index,
                status="running",
            )
            session.add(agent_session)
            await session.flush()
            result_ids: dict[str, int] = {}
            for message in messages:
                row = await self.append_message_in_session(
                    session,
                    agent_session.id,
                    message,
                    publish_event=False,
                )
                if message.get("role") == "tool":
                    result_ids[message.get("tool_call_id")] = row.id
            rows = await session.execute(
                select(AgentTeamToolCall).where(
                    AgentTeamToolCall.session_id == agent_session.id
                )
            )
            for call in rows.scalars():
                state = tool_states.get(call.tool_call_id, {})
                # Missing original evidence is uncertain, never a fresh call.
                call.status = state.get("status") or "cancelled"
                call.result_message_id = result_ids.get(call.tool_call_id)
                if state.get("name") is not None:
                    call.name = state["name"]
                if state.get("arguments_hash") is not None:
                    call.arguments_hash = state["arguments_hash"]
                if call.status in {"completed", "failed", "cancelled"}:
                    call.completed_at = utc_now()
            await session.commit()
            await session.refresh(agent_session)

        await _publish(
            "agent:session_started",
            {
                "task_id": self.task_id,
                "session_id": agent_session.id,
                "iteration": iteration_number,
                "role_name": "agent",
            },
        )
        return agent_session

    async def load_messages(self, session_id: int) -> list[dict[str, Any]]:
        async with db_module.async_session() as session:
            result = await session.execute(
                select(AgentTeamMessage)
                .where(AgentTeamMessage.session_id == session_id)
                .order_by(AgentTeamMessage.seq)
            )
            messages = []
            for item in result.scalars():
                messages.append(json.loads(item.message_json))
            return messages

    async def append_message(
        self,
        session_id: int,
        message: dict[str, Any],
        finish_reason: str | None = None,
    ) -> int:
        async with db_module.async_session() as session:
            msg = await self.append_message_in_session(
                session,
                session_id=session_id,
                message=message,
                finish_reason=finish_reason,
            )
            await session.commit()
            return msg.id

    async def append_guidance_message(
        self,
        session_id: int,
        message: dict[str, Any],
        prompt_ids: tuple[int, ...] | list[int],
        *,
        prompt_status: Literal["pending", "sending"] = "pending",
    ) -> int:
        """Persist a guidance user message and consume its queue atomically.

        The queue rows are deliberately updated in the same transaction as
        the checkpoint message. A retry can therefore inspect the stable
        ``guidance_ids`` on the message and never acknowledge text that was
        not actually admitted to the model context.
        """
        ids = tuple(int(item) for item in prompt_ids)
        async with db_module.async_session() as session:
            msg = await self.append_message_in_session(
                session,
                session_id=session_id,
                message=message,
                publish_event=False,
            )
            if ids:
                consumed = await session.execute(
                    update(AgentTeamUserPrompt)
                    .where(
                        AgentTeamUserPrompt.task_id == self.task_id,
                        AgentTeamUserPrompt.id.in_(ids),
                        AgentTeamUserPrompt.status == prompt_status,
                    )
                    .values(status="consumed", consumed_at=utc_now())
                )
                if prompt_status == "sending" and consumed.rowcount != len(ids):
                    raise RuntimeBindingConflict(
                        "Codex guidance no longer owns its delivery"
                    )
            event = {
                "task_id": self.task_id,
                "session_id": session_id,
                "msg_id": msg.id,
                "role": msg.role,
                "seq": msg.seq,
            }
            await session.commit()
        await _publish("agent:message_added", event)
        return event["msg_id"]

    async def append_message_in_session(
        self,
        db: AsyncSession,
        session_id: int,
        message: dict[str, Any],
        finish_reason: str | None = None,
        *,
        publish_event: bool = True,
    ) -> AgentTeamMessage:
        # Lock allocation together with the insert, including guidance writers
        # in other transactions. A batch never allocates message seq concurrently.
        agent_session = await db.get(AgentTeamSession, session_id, with_for_update=True)
        if agent_session is None:
            raise ValueError(f"AgentTeamSession 不存在: {session_id}")

        seq = int(agent_session.last_seq or 0) + 1
        msg = AgentTeamMessage(
            session_id=session_id,
            seq=seq,
            role=str(message.get("role") or ""),
            content=message.get("content"),
            message_json=json.dumps(message, ensure_ascii=False, default=str),
            tool_call_id=message.get("tool_call_id"),
            finish_reason=finish_reason,
        )
        db.add(msg)
        await db.flush()

        agent_session.last_seq = seq
        task = await db.get(AgentTeamTask, self.task_id)
        if task is not None:
            task.last_checkpoint_at = utc_now()

        tool_calls = message.get("tool_calls") or []
        if isinstance(tool_calls, list):
            for tool_call in tool_calls:
                parsed = _normalize_tool_call(tool_call)
                db.add(
                    AgentTeamToolCall(
                        session_id=session_id,
                        assistant_message_id=msg.id,
                        tool_call_id=parsed["id"],
                        name=parsed["name"],
                        arguments_json=parsed["arguments"],
                        arguments_hash=_hash_arguments(parsed["arguments"]),
                        status="pending",
                    )
                )

        if publish_event:
            await _publish(
                "agent:message_added",
                {
                    "task_id": self.task_id,
                    "session_id": session_id,
                    "msg_id": msg.id,
                    "role": msg.role,
                    "seq": seq,
                },
            )
        return msg

    async def mark_tool_call_running(self, session_id: int, tool_call_id: str) -> None:
        async with db_module.async_session() as session:
            tool_call = await self._get_tool_call(session, session_id, tool_call_id)
            if tool_call is None:
                raise ValueError("Tool call checkpoint is missing")
            if tool_call.status == "completed" or tool_call.result_message_id:
                raise ValueError("Tool call already completed; cannot execute again")
            tool_call.status = "running"
            tool_call.started_at = utc_now()
            await session.commit()
            tool_name = tool_call.name

        await _publish(
            "agent:tool_started",
            {
                "task_id": self.task_id,
                "session_id": session_id,
                "tool_call_id": tool_call_id,
                "tool_name": tool_name,
            },
        )

    async def load_tool_call_states(self, session_id: int) -> dict[str, dict[str, Any]]:
        async with db_module.async_session() as session:
            rows = await session.execute(
                select(AgentTeamToolCall).where(
                    AgentTeamToolCall.session_id == session_id
                )
            )
            return {
                row.tool_call_id: {
                    "name": row.name,
                    "arguments_hash": row.arguments_hash,
                    "status": row.status,
                    "result_message_id": row.result_message_id,
                }
                for row in rows.scalars()
            }

    async def record_tool_result(
        self,
        session_id: int,
        tool_call_id: str,
        message: dict[str, Any],
        status: str,
        error: str = "",
    ) -> int:
        """Atomically append a result and commit its call state.

        A crash cannot leave a successful mutation result with a stale running
        status (or vice versa). Callers serialize this method in model order.
        """
        if status not in {"completed", "failed", "cancelled"}:
            raise ValueError("Invalid tool result status")
        async with db_module.async_session() as session:
            message_row = await self.append_message_in_session(
                session, session_id, message
            )
            call = await self._get_tool_call(session, session_id, tool_call_id)
            if call is None:
                raise ValueError("Tool call checkpoint is missing")
            call.status = status
            call.result_message_id = message_row.id
            call.completed_at = utc_now()
            call.error_message = error or None
            await session.commit()
            message_id = message_row.id
        await _publish(
            f"agent:tool_{status}",
            {
                "task_id": self.task_id,
                "session_id": session_id,
                "tool_call_id": tool_call_id,
            },
        )
        return message_id

    async def mark_tool_call_cancelled(
        self, session_id: int, tool_call_id: str
    ) -> None:
        async with db_module.async_session() as session:
            call = await self._get_tool_call(session, session_id, tool_call_id)
            if call is None:
                return
            call.status = "cancelled"
            call.completed_at = utc_now()
            call.error_message = "Interrupted; reconcile mutations before retry"
            await session.commit()

    async def finish_session(
        self, session_id: int, outcome: str, payload: dict[str, Any]
    ) -> None:
        """Commit the structured outcome and matching session status together."""
        if outcome not in {"success", "cancelled", "blocked", "unrecoverable_error"}:
            raise ValueError("Invalid Agent outcome")
        status = "completed" if outcome == "success" else outcome
        prompt_tokens, completion_tokens = await self.load_usage(session_id)
        payload = {
            **payload,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
        }
        async with db_module.async_session() as session:
            row = await session.get(AgentTeamSession, session_id)
            if row is None:
                raise ValueError("Agent session checkpoint is missing")
            row.status = status
            row.result_payload = json.dumps(payload, ensure_ascii=False, default=str)
            row.tool_calls_count = payload.get("tool_calls_count", 0)
            row.error_message = payload.get("error") or None
            row.completed_at = utc_now()
            await session.commit()
        await _publish(
            "agent:session_completed",
            {"task_id": self.task_id, "session_id": session_id, "status": status},
        )

    async def mark_tool_call_completed(
        self,
        session_id: int,
        tool_call_id: str,
        result_message_id: int,
    ) -> None:
        async with db_module.async_session() as session:
            tool_call = await self._get_tool_call(session, session_id, tool_call_id)
            if tool_call is None:
                return
            tool_call.status = "completed"
            tool_call.result_message_id = result_message_id
            tool_call.completed_at = utc_now()
            tool_call.error_message = None
            await session.commit()
            tool_name = tool_call.name

        await _publish(
            "agent:tool_completed",
            {
                "task_id": self.task_id,
                "session_id": session_id,
                "tool_call_id": tool_call_id,
                "tool_name": tool_name,
            },
        )

    async def mark_tool_call_failed(
        self,
        session_id: int,
        tool_call_id: str,
        error_message: str,
    ) -> None:
        async with db_module.async_session() as session:
            tool_call = await self._get_tool_call(session, session_id, tool_call_id)
            if tool_call is None:
                return
            tool_call.status = "failed"
            tool_call.error_message = error_message
            await session.commit()
            tool_name = tool_call.name

        await _publish(
            "agent:tool_failed",
            {
                "task_id": self.task_id,
                "session_id": session_id,
                "tool_call_id": tool_call_id,
                "tool_name": tool_name,
                "error": error_message,
            },
        )

    async def complete_session(
        self,
        session_id: int,
        tool_calls_count: int = 0,
    ) -> None:
        await self._set_session_status(session_id, "completed", tool_calls_count)

    async def fail_session(self, session_id: int, error_message: str) -> None:
        await self._set_session_status(
            session_id, "failed", error_message=error_message
        )

    async def get_resume_cursor(self) -> ResumeCursor | None:
        async with db_module.async_session() as session:
            binding = await self._load_runtime_binding(session, self.task_id)
            if binding is not None:
                if binding["backend"] != "pi":
                    raise RuntimeBindingConflict(
                        "Native Agent recovery requires verification of its saved turn"
                    )
                bound_session = await session.get(
                    AgentTeamSession, binding["checkpoint_session_id"]
                )
                if (
                    bound_session is None
                    or bound_session.task_id != self.task_id
                    or bound_session.role_name != "agent"
                ):
                    raise RuntimeBindingConflict(
                        "Bound Agent checkpoint is unavailable"
                    )
                return ResumeCursor(
                    bound_session.id,
                    bound_session.iteration_number,
                    bound_session.role_name,
                    bound_session.status,
                )
            result = await session.execute(
                select(AgentTeamSession)
                .where(
                    AgentTeamSession.task_id == self.task_id,
                    AgentTeamSession.role_name.not_in(("subagent", "harness_control")),
                )
                .order_by(desc(AgentTeamSession.id))
                .limit(1)
            )
            agent_session = result.scalar_one_or_none()
            if agent_session is None:
                return None
            return ResumeCursor(
                session_id=agent_session.id,
                iteration_number=agent_session.iteration_number,
                role_name=agent_session.role_name,
                status=agent_session.status,
            )

    async def get_latest_completed_session(
        self, iteration_number: int, role_name: str
    ) -> int | None:
        async with db_module.async_session() as session:
            result = await session.execute(
                select(AgentTeamSession.id)
                .where(
                    AgentTeamSession.task_id == self.task_id,
                    AgentTeamSession.iteration_number == iteration_number,
                    AgentTeamSession.role_name == role_name,
                    AgentTeamSession.role_name.not_in(("subagent", "harness_control")),
                    AgentTeamSession.status == "completed",
                )
                .order_by(desc(AgentTeamSession.id))
                .limit(1)
            )
            return result.scalar_one_or_none()

    async def has_resume_state(self) -> bool:
        return await self.get_resume_cursor() is not None

    async def save_session_result(
        self, session_id: int, payload: dict[str, Any]
    ) -> None:
        """Persist a structured result payload (FullStackResult or ReviewResult)."""
        async with db_module.async_session() as session:
            agent_session = await session.get(AgentTeamSession, session_id)
            if agent_session is None:
                return
            agent_session.result_payload = json.dumps(
                payload, ensure_ascii=False, default=str
            )
            await session.commit()

    async def load_session_result(self, session_id: int) -> dict[str, Any] | None:
        """Load a previously persisted structured result from the session."""
        async with db_module.async_session() as session:
            agent_session = await session.get(AgentTeamSession, session_id)
            if agent_session is None or not agent_session.result_payload:
                return None
            try:
                return json.loads(agent_session.result_payload)
            except json.JSONDecodeError:
                return None

    async def _set_session_status(
        self,
        session_id: int,
        status: str,
        tool_calls_count: int = 0,
        error_message: str | None = None,
    ) -> None:
        async with db_module.async_session() as session:
            agent_session = await session.get(AgentTeamSession, session_id)
            if agent_session is None:
                return
            agent_session.status = status
            if tool_calls_count:
                agent_session.tool_calls_count = tool_calls_count
            agent_session.error_message = error_message
            agent_session.completed_at = utc_now()
            await session.commit()
            role_name = agent_session.role_name

        await _publish(
            "agent:session_completed",
            {
                "task_id": self.task_id,
                "session_id": session_id,
                "role_name": role_name,
                "status": status,
            },
        )

    async def _get_tool_call(
        self,
        db: AsyncSession,
        session_id: int,
        tool_call_id: str,
    ) -> AgentTeamToolCall | None:
        result = await db.execute(
            select(AgentTeamToolCall).where(
                AgentTeamToolCall.session_id == session_id,
                AgentTeamToolCall.tool_call_id == tool_call_id,
            )
        )
        return result.scalar_one_or_none()


def _normalize_tool_call(tool_call: Any) -> dict[str, str]:
    if isinstance(tool_call, dict):
        function = tool_call.get("function") or {}
        return {
            "id": str(tool_call.get("id") or ""),
            "name": str(function.get("name") or ""),
            "arguments": str(function.get("arguments") or ""),
        }
    function = getattr(tool_call, "function", None)
    return {
        "id": str(getattr(tool_call, "id", "")),
        "name": str(getattr(function, "name", "")),
        "arguments": str(getattr(function, "arguments", "")),
    }


async def _publish(event_type: str, data: dict[str, Any]) -> None:
    """发布 SSE 事件（延迟导入避免循环依赖）。"""
    try:
        from backend.webui.sse import publish_event

        await publish_event(event_type, data)
    except Exception as exc:
        logger.debug("SSE 发布事件失败: {}", exc)


def _hash_arguments(arguments: str) -> str:
    return hashlib.sha256(arguments.encode("utf-8")).hexdigest()
