"""Trusted App-side controller for one registered sandboxd Responses stream."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import math
import re
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from uuid import NAMESPACE_URL, uuid5

import httpx

from backend.core.ai_protocol.errors import ReviewCancelledError
from backend.core.ai_protocol.models import ProtocolFamily, ResolvedModel
from backend.core.config import get_settings
from backend.core.log_sanitizer import sensitive_log_scope
from backend.models import database
from backend.models.chat_models import ChatTurn
from backend.services.agent_team.sandbox_client import SandboxExecutionRunner
from backend.services.billing_context import get_billing_context
from backend.services.billing_service import BillingError
from backend.services.chat_execution_scope import ChatExecutionScope, active_chat_turn
from backend.services.codex_app_server import (
    CodexAppServerSession,
    CodexReadOnlyCall,
    CodexReadOnlyTool,
    CodexTurnResult,
    WorkspaceApprovalHandler,
)
from backend.services.codex_registration_authority import CodexRegistrationAuthority
from backend.services.codex_responses_meter import (
    CodexResponsesCall,
    CodexResponsesIdentity,
    CodexResponsesRejected,
)
from backend.services.codex_workspace_approval import CodexWorkspaceReceipt
from backend.services.codex_workspace_responses import (
    CodexWorkspaceResponsesRelay,
    WorkspaceUsageHandler,
)
from backend.services.managed_agent_scope import managed_agent_task_is_live
from backend.services.service_execution_capacity import ExecutionOwnership
from sandboxer.src.sakura_ai_sandboxer.codex_approvals import CodexApprovalMode
from sandboxer.src.sakura_ai_sandboxer.codex_enrollment import (
    codex_chat_provider_call_id,
    codex_provider_call_id,
)
from sandboxer.src.sakura_ai_sandboxer.codex_tool_policy import (
    CHAT_EVIDENCE_TOOL,
    CodexChatScope,
    CodexReadToolSpec,
    canonical,
    tool_arguments,
)
from sandboxer.src.sakura_ai_sandboxer.codex_workspace_wire import (
    MANAGED_WORKSPACE_TOOLS,
    WORKSPACE_TOOLS,
    codex_workspace_call_id,
)
from sandboxer.src.sakura_ai_sandboxer.image_reference import (
    is_immutable_image_reference,
)

_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
_BASE = "/v1/runtime-sessions"


class _ExistingProviderRelay(CodexResponsesRejected):
    """A different observed or uncertain controller already owns the stream."""


@dataclass(frozen=True, slots=True)
class RegisteredCodexSession:
    request_id: str
    lease_fingerprint: str
    session_token: str = field(repr=False)


class _RegisteredTransport:
    """Use the same token- and sequence-fenced socket as the metered relay."""

    def __init__(
        self, control: CodexProviderControl, session: RegisteredCodexSession
    ) -> None:
        self._control = control
        self._session = session
        self._sent = self._received = 0

    async def send_line(self, data: bytes) -> None:
        await self._control._require_live()
        reply = await self._control._request(
            "POST", f"stdin/{self._sent}", session=self._session, raw_body=data
        )
        if (
            type(reply.get("sequence")) is not int
            or reply.get("sequence") != self._sent
            or reply.get("delivered") is not True
        ):
            raise CodexResponsesRejected(
                "Managed Codex input acknowledgement does not match"
            )
        self._sent += 1

    async def receive_line(self, maximum_bytes: int) -> bytes:
        while True:
            await self._control._require_live()
            reply = await self._control._request(
                "GET", f"stdout/{self._received}", session=self._session
            )
            if (
                type(reply.get("sequence")) is not int
                or reply["sequence"] != self._received
            ):
                raise CodexResponsesRejected(
                    "Managed Codex output sequence does not match"
                )
            if reply.get("state") == "pending":
                await asyncio.sleep(self._control._poll)
                continue
            if reply.get("state") == "closed":
                return b""
            line = reply.get("line")
            if reply.get("state") != "ready" or not isinstance(line, str):
                raise CodexResponsesRejected("Managed Codex output is invalid")
            data = line.encode()
            if len(data) > maximum_bytes:
                raise CodexResponsesRejected("Managed Codex output exceeds its limit")
            self._received += 1
            return data

    async def aclose(self) -> None:
        await self._control.close(self._session)


class CodexProviderControl:
    """Bind the already selected task, exact SQL lease and frozen provider route."""

    def __init__(
        self,
        runner: SandboxExecutionRunner,
        *,
        task_id: int | None = None,
        execution_round: int | None = None,
        owner: ExecutionOwnership,
        candidate: ResolvedModel,
        chat: ChatExecutionScope | None = None,
        read_idle: float | None = None,
        session_factory=None,
        poll_seconds: float = 0.2,
        authority: CodexRegistrationAuthority | None = None,
        read_tool: CodexReadToolSpec | None = None,
        approved_image_digest: str | None = None,
        workspace_mode: CodexApprovalMode | None = None,
        workspace_allowed: Callable[[], Awaitable[bool]] | None = None,
        isolated_executor: bool = False,
    ) -> None:
        billing = get_billing_context()
        image = (
            approved_image_digest
            if approved_image_digest is not None
            else runner.config.expected_runner_image_digest
        )
        if read_idle is None:
            read_idle = get_settings().ai_api_timeout_seconds
        if chat is None:
            admitted_carrier = (
                type(task_id) is int
                and task_id > 0
                and type(execution_round) is int
                and execution_round >= 0
                and owner.feature == "agent"
                and billing is not None
                and billing.feature == "agent"
                and billing.source.get("agent_task_id") == task_id
            )
        else:
            admitted_carrier = (
                isinstance(chat, ChatExecutionScope)
                and task_id is None
                and execution_round is None
                and owner.feature == "chat"
                and billing is not None
                and billing.feature == "chat"
                and billing.user_id == chat.user_id
                and billing.operation_id == chat.turn_id
                and billing.source.get("chat_turn_id") == chat.turn_id
                and billing.source.get("chat_conversation_id") == chat.conversation_id
                and bool(chat.repository and chat.repository_id and chat.username)
                and chat.approval_mode == "ask"
                and isinstance(read_tool, CodexReadToolSpec)
                and read_tool.name == CHAT_EVIDENCE_TOOL
            )
        if (
            not admitted_carrier
            or billing is None
            or (approved_image_digest is not None and authority is None)
            or billing.operation_id != owner.operation_id
            or (isolated_executor and workspace_mode is None)
            or (
                workspace_allowed is not None
                and (workspace_mode is None or not callable(workspace_allowed))
            )
            or candidate.effective_protocol is not ProtocolFamily.OPENAI_RESPONSES
            or not candidate.account_id
            or not candidate.model.capabilities.token_usage
            or workspace_mode is not None
            and (
                not isinstance(workspace_mode, CodexApprovalMode)
                or authority is None
                or chat is not None
                or read_tool is not None
                or not candidate.model.capabilities.tools
            )
            or read_tool is not None
            and (
                authority is None
                or not isinstance(read_tool, CodexReadToolSpec)
                or not candidate.model.capabilities.tools
            )
            or not isinstance(image, str)
            or not is_immutable_image_reference(image)
            or not math.isfinite(read_idle)
            or read_idle <= 0
            or not math.isfinite(poll_seconds)
            or poll_seconds <= 0
        ):
            raise CodexResponsesRejected("Managed provider admission is invalid")
        self._runner = runner
        self._workspace_mode = workspace_mode
        self._workspace_allowed = workspace_allowed
        self._isolated_executor = isolated_executor
        self._task_id = task_id
        self._round = execution_round
        self._chat = chat
        self._chat_wire = (
            CodexChatScope(conversation_id=chat.conversation_id, turn_id=chat.turn_id)
            if chat is not None
            else None
        )
        self._owner = owner
        self._fingerprint = hashlib.sha256(owner.token.encode()).hexdigest()
        self._candidate = copy.deepcopy(candidate)
        self._billing = billing
        self._image = image
        # A replacement owner of the same execution cannot create a new
        # billable call because a previous controller's open ACK was lost.
        carrier = (
            f"chat:{chat.conversation_id}:{chat.turn_id}"
            if chat is not None
            else f"{task_id}:{execution_round}"
        )
        self._request_id = uuid5(
            NAMESPACE_URL, f"sakura:codex-session:{billing.operation_id}:{carrier}"
        ).hex
        self._read_idle = float(read_idle)
        self._authority = authority
        self._grant = None
        self._poll = poll_seconds
        self._factory = session_factory or database.async_session
        self._read_tool = read_tool
        self._first_payload: dict | None = None
        self._first_output: list | None = None
        self._read_call: dict | None = None
        self._read_started = False
        self._read_result: str | None = None
        self._workspace_started = False

    async def _live(self) -> bool:
        if self._workspace_allowed is not None and not await self._workspace_allowed():
            return False
        if self._chat is None:
            assert self._task_id is not None and self._round is not None
            return await managed_agent_task_is_live(
                self._runner,
                self._owner,
                task_id=self._task_id,
                execution_round=self._round,
                user_id=self._billing.user_id,
                session_factory=self._factory,
            )
        if self._factory is None:
            return False
        async with self._factory() as db:
            return (
                await db.scalar(
                    active_chat_turn(self._chat, self._owner).where(
                        ChatTurn.codex_image_digest == self._image,
                        ChatTurn.codex_workspace_key == self._runner.workspace_key,
                    )
                )
                == self._chat.turn_id
            )

    async def _require_live(self) -> None:
        if get_billing_context() != self._billing or not await self._live():
            raise ReviewCancelledError("Managed provider execution ownership was lost")

    async def _request(
        self,
        method: str,
        path: str,
        payload=None,
        *,
        session=None,
        raw_body: bytes | None = None,
    ) -> dict:
        token = None
        if session is not None:
            self._check_session(session)
            path = f"{_BASE}/{session.request_id}/{path}"
            token = session.session_token
        with sensitive_log_scope(token):
            reply = await self._runner._request(
                method,
                path,
                payload,
                managed_session_token=token,
                **({"raw_body": raw_body} if raw_body is not None else {}),
            )
        data = reply.get("data")
        if not isinstance(data, dict):
            raise CodexResponsesRejected("Managed provider control response is invalid")
        return data

    def _check_session(self, session: RegisteredCodexSession) -> None:
        if (
            session.request_id != self._request_id
            or not _TOKEN.fullmatch(session.session_token)
            or session.lease_fingerprint != self._fingerprint
        ):
            raise CodexResponsesRejected("Managed provider session does not match")

    def _revoke_registration(self) -> None:
        if self._authority is not None and self._grant is not None:
            self._authority.revoke(self._grant)
            self._grant = None

    async def open(self) -> RegisteredCodexSession:
        await self._require_live()
        request_id = self._request_id
        scope = {
            "backend": "codex_app_server",
            "request_id": request_id,
            "workspace_key": self._runner.workspace_key,
            "lease_fingerprint": self._fingerprint,
            "image_digest": self._image,
            "model_id": self._candidate.model.model_id,
            "read_idle_seconds": self._read_idle,
        }
        if self._chat_wire is not None:
            scope["chat"] = self._chat_wire.model_dump(mode="json")
        else:
            scope.update(task_id=self._task_id, execution_round=self._round)
        if self._read_tool is not None:
            scope["read_tool"] = self._read_tool.model_dump(mode="json")
        if self._workspace_mode is not None:
            scope["workspace_mode"] = self._workspace_mode.value
            context_window = self._candidate.model.context_window_tokens
            if context_window > 0:
                scope["workspace_context_window"] = context_window
        if self._authority is not None:
            self._grant = self._authority.issue(scope, self._live)
        try:
            data = await self._request("POST", f"{_BASE}/registered", scope)
            token = data.get("session_token")
            if (
                data.get("backend") != "codex_app_server"
                or data.get("request_id") != request_id
                or not isinstance(token, str)
                or not _TOKEN.fullmatch(token)
            ):
                raise CodexResponsesRejected(
                    "Managed provider registration response is invalid"
                )
            session = RegisteredCodexSession(request_id, self._fingerprint, token)
            try:
                if data.get("isolated_executor", False) is not self._isolated_executor:
                    raise CodexResponsesRejected(
                        "Managed Codex execution environment does not match"
                    )
                await self._require_live()
            except BaseException:
                with suppress(Exception):
                    await self.close(session)
                raise
        except BaseException:
            self._revoke_registration()
            raise
        return session

    async def close(self, session: RegisteredCodexSession) -> None:
        self._check_session(session)
        self._revoke_registration()
        # Cleanup remains authorized after the database lease is revoked.
        await self._request("POST", "cancel", session=session)

    async def relay_once(
        self, session: RegisteredCodexSession, *, provider_client: httpx.AsyncClient
    ) -> None:
        if self._read_tool is not None or self._workspace_mode is not None:
            raise CodexResponsesRejected(
                "The managed tool lane requires its native tool controller"
            )
        try:
            await self._relay_once(session, provider_client=provider_client)
        except _ExistingProviderRelay:
            # A duplicate control attachment must not stop its live owner.
            # An unattached uncertain stream will expire under its own lease.
            raise
        except BaseException:
            with suppress(Exception):
                await self.close(session)
            raise

    async def _relay_once(
        self,
        session: RegisteredCodexSession,
        *,
        provider_client: httpx.AsyncClient,
        continuation: bool = False,
        workspace: CodexWorkspaceResponsesRelay | None = None,
        ordinal: int = 0,
        native: CodexAppServerSession | None = None,
    ) -> bool:
        query = f"?ordinal={ordinal}" if workspace is not None else ""
        while True:
            await self._require_live()
            data = await self._request(
                "GET", f"provider/request{query}", session=session
            )
            if data.get("state") == "finished":
                if workspace is None:
                    return False
                await asyncio.sleep(self._poll)
                continue
            if data.get("state") != "pending":
                break
            await asyncio.sleep(self._poll)
        if workspace is not None:
            assert self._task_id is not None and self._round is not None
            if type(data.get("ordinal")) is not int or data["ordinal"] != ordinal:
                raise CodexResponsesRejected(
                    "Managed workspace call order does not match"
                )
            call_id = codex_workspace_call_id(
                self._task_id, self._round, session.request_id, ordinal
            )
        elif self._chat_wire is not None:
            call_id = codex_chat_provider_call_id(
                self._chat_wire.conversation_id,
                self._chat_wire.turn_id,
                session.request_id,
                continuation=continuation,
            )
        else:
            assert self._task_id is not None and self._round is not None
            call_id = codex_provider_call_id(
                self._task_id,
                self._round,
                session.request_id,
                continuation=continuation,
            )

        def steering_id(data: dict) -> int:
            if (
                workspace is None
                or native is None
                or data.get("call_id") != call_id
                or type(data.get("ordinal")) is not int
                or data["ordinal"] != ordinal
                or type(data.get("steer_id")) is not int
                or data["steer_id"] <= 0
            ):
                raise CodexResponsesRejected(
                    "Managed stream replacement is outside the turn"
                )
            return data["steer_id"]

        async def confirm_replacement(request_id: int) -> None:
            if native is None or not await native.confirm_stream_replacement(
                request_id
            ):
                raise CodexResponsesRejected(
                    "Managed stream replacement has no native guidance acknowledgement"
                )
            await self._require_live()

        if data.get("state") == "superseded" and workspace is not None:
            await confirm_replacement(steering_id(data))
            workspace.advance_after_steering(ordinal)
            return True
        payload = data.get("payload")
        if (
            data.get("state") != "ready"
            or data.get("call_id") != call_id
            or not isinstance(payload, dict)
            or payload.get("model") != self._candidate.model.model_id
            or type(data.get("next_sequence")) is not int
            or data["next_sequence"] < 0
        ):
            raise CodexResponsesRejected("Managed provider response does not match")
        if data["next_sequence"] != 0:
            raise _ExistingProviderRelay("Managed provider replay cannot be resumed")
        prefix_count = None
        if continuation:
            prefix_count = self._check_continuation(payload)
        elif self._read_tool is not None:
            self._first_payload = copy.deepcopy(payload)
        identity = CodexResponsesIdentity(
            self._task_id,
            session.request_id,
            call_id,
            self._candidate.model.model_id,
            chat=self._chat_wire,
        )
        cancel = asyncio.Event()
        sequence = 0
        replacement = None

        async def publish(kind: str, event: dict | None = None) -> None:
            nonlocal sequence, replacement
            if (
                self._read_tool is not None
                and not continuation
                and event is not None
                and event.get("type") == "response.completed"
            ):
                self._record_read_tool_call(event)
            payload = {
                "call_id": call_id,
                "sequence": sequence,
                "kind": kind,
                "event": event,
            }
            async with asyncio.timeout(self._read_idle):
                while True:
                    await self._require_live()
                    result = await self._request(
                        "POST", "provider/frame", payload, session=session
                    )
                    if result.get("sequence") != sequence:
                        break
                    if result.get("state") == "superseded":
                        replacement = steering_id(result)
                        raise ReviewCancelledError(
                            "Codex replaced the model stream after guidance"
                        )
                    if result.get("state") == "accepted":
                        sequence += 1
                        return
                    if result.get("state") != "pending":
                        break
                    await asyncio.sleep(self._poll)
            raise CodexResponsesRejected("Managed provider frame was not accepted")

        async def monitor() -> None:
            nonlocal replacement
            while not cancel.is_set():
                try:
                    await self._require_live()
                    status = await self._request(
                        "GET", f"provider/status{query}", session=session
                    )
                    if status.get("state") == "superseded":
                        replacement = steering_id(status)
                        cancel.set()
                        return
                    if status.get("state") != "ready":
                        raise CodexResponsesRejected(
                            "Managed provider stream was revoked"
                        )
                except Exception:
                    cancel.set()
                    return
                await asyncio.sleep(self._poll)

        watcher = asyncio.create_task(monitor())
        try:
            if workspace is None:
                meter = CodexResponsesCall(
                    identity,
                    billing=self._billing,
                    provider_id=self._candidate.provider.id,
                    account_id=self._candidate.account_id,
                    check_live=self._live,
                    cancel_event=cancel,
                    read_timeout=self._read_idle,
                )
                await meter.run_provider(
                    identity,
                    candidate=self._candidate,
                    client=provider_client,
                    payload=payload,
                    emit=lambda event: publish("event", event),
                    emit_read_progress=lambda: publish("progress"),
                    read_tool=self._read_tool,
                    prefix_count=prefix_count,
                )
            else:
                await workspace.forward(
                    ordinal,
                    payload,
                    client=provider_client,
                    emit=lambda event: publish("event", event),
                    emit_read_progress=lambda: publish("progress"),
                    cancel_event=cancel,
                )
        except ReviewCancelledError:
            if workspace is None or replacement is None:
                raise
            await confirm_replacement(replacement)
            workspace.advance_after_steering(ordinal)
            return True
        except BillingError as exc:
            if exc.code == "duplicate_actual_request":
                raise _ExistingProviderRelay(
                    "Managed provider attempt was already admitted"
                ) from exc
            raise
        finally:
            watcher.cancel()
            with suppress(asyncio.CancelledError):
                await watcher
        try:
            await publish("completed")
        except ReviewCancelledError:
            if workspace is None or replacement is None:
                raise
            await confirm_replacement(replacement)
        return True

    def _record_read_tool_call(self, event: dict) -> None:
        output = event.get("response", {}).get("output")
        if not isinstance(output, list):
            raise CodexResponsesRejected("Managed provider terminal output is invalid")
        calls = [item for item in output if item.get("type") == "function_call"]
        if len(calls) > 1 or (
            calls
            and (
                self._read_tool is None or calls[0].get("name") != self._read_tool.name
            )
        ):
            raise CodexResponsesRejected(
                "Managed provider tool output is outside the read scope"
            )
        self._first_output = copy.deepcopy(output)
        self._read_call = copy.deepcopy(calls[0]) if calls else None

    def _check_continuation(self, payload: dict) -> int:
        first_inputs = self._first_payload.get("input") if self._first_payload else None
        supplied = payload.get("input")
        if (
            self._read_result is None
            or self._read_call is None
            or self._first_output is None
            or not isinstance(first_inputs, list)
            or not isinstance(supplied, list)
            or len(supplied) != len(first_inputs) + len(self._first_output) + 1
            or canonical(supplied[:-1])
            != canonical([*first_inputs, *self._first_output])
            or canonical(
                {key: value for key, value in payload.items() if key != "input"}
            )
            != canonical(
                {
                    **{
                        key: value
                        for key, value in self._first_payload.items()
                        if key != "input"
                    },
                    "tools": [],
                }
            )
        ):
            raise CodexResponsesRejected(
                "Managed continuation does not match App evidence"
            )
        result = supplied[-1]
        if (
            not isinstance(result, dict)
            or result.keys() != {"type", "id", "call_id", "output"}
            or result["type"] != "function_call_output"
            or result["call_id"] != self._read_call["call_id"]
            or result["output"] != self._read_result
        ):
            raise CodexResponsesRejected(
                "Managed continuation changed the authorized result"
            )
        return len(first_inputs)

    async def run_workspace_turn(
        self,
        text: str,
        *,
        provider_client: httpx.AsyncClient,
        on_started: Callable[[str, str], Awaitable[None]],
        on_approval: WorkspaceApprovalHandler | None = None,
        on_effect: Callable[[CodexWorkspaceReceipt], Awaitable[None]] | None = None,
        on_delta: Callable[[str], Awaitable[None]] | None = None,
        on_usage: WorkspaceUsageHandler | None = None,
        on_steering: Callable[[CodexAppServerSession, str, str], Awaitable[None]]
        | None = None,
    ) -> CodexTurnResult:
        """Run an enrolled snapshot with separately metered native Responses requests."""
        if self._workspace_started:
            raise CodexResponsesRejected("Managed workspace turn was already started")
        mode = self._workspace_mode
        if (
            mode is None
            or self._task_id is None
            or self._round is None
            or not callable(on_started)
            or (mode == CodexApprovalMode.ASK) != (on_approval is not None)
            or (on_approval is not None and not callable(on_approval))
        ):
            raise CodexResponsesRejected("Managed workspace was not admitted")
        workspace = CodexWorkspaceResponsesRelay(
            task_id=self._task_id,
            execution_round=self._round,
            session_id=self._request_id,
            mode=mode,
            allowed_tools=WORKSPACE_TOOLS
            if self._isolated_executor
            else MANAGED_WORKSPACE_TOOLS,
            candidate=self._candidate,
            billing=self._billing,
            check_live=self._live,
            cancel_event=asyncio.Event(),
            read_timeout=self._read_idle,
            on_usage=on_usage,
        )
        self._workspace_started = True
        session = await self.open()
        native = CodexAppServerSession(_RegisteredTransport(self, session))
        started = asyncio.Event()
        turn: tuple[str, str] | None = None

        async def bind_started(thread_id: str, turn_id: str) -> None:
            nonlocal turn
            await self._require_live()
            await on_started(thread_id, turn_id)
            turn = (thread_id, turn_id)
            started.set()

        async def steer() -> None:
            await started.wait()
            assert on_steering is not None and turn is not None
            await on_steering(native, *turn)

        async def relay() -> None:
            await started.wait()
            ordinal = 0
            while await self._relay_once(
                session,
                provider_client=provider_client,
                workspace=workspace,
                ordinal=ordinal,
                native=native,
            ):
                ordinal += 1

        try:
            async with asyncio.TaskGroup() as group:
                provider_task = group.create_task(relay())
                steering_task = group.create_task(steer()) if on_steering else None
                await native.open_workspace_thread(
                    model=self._candidate.model.model_id,
                    approval_mode=mode,
                    isolated_executor=self._isolated_executor,
                )
                result = await native.run_workspace_turn(
                    text,
                    on_started=bind_started,
                    on_approval=on_approval,
                    on_effect=on_effect,
                    on_delta=on_delta,
                )
                provider_task.cancel()
                if steering_task is not None:
                    await steering_task
            return result
        finally:
            await native.aclose()

    async def run_read_tool_turn(
        self,
        text: str,
        *,
        provider_client: httpx.AsyncClient,
        execute: Callable[[CodexReadOnlyCall], Awaitable[str]],
        on_delta: Callable[[str], Awaitable[None]] | None = None,
    ) -> CodexTurnResult:
        """Run one authorized read tool with an independently metered continuation."""
        spec = self._read_tool
        if spec is None or not callable(execute):
            raise CodexResponsesRejected(
                "Managed provider tool route has no admitted read tool"
            )
        session = await self.open()
        native = CodexAppServerSession(_RegisteredTransport(self, session))

        async def relay() -> None:
            if not await self._relay_once(session, provider_client=provider_client):
                raise CodexResponsesRejected(
                    "Managed tool turn has no first provider receipt"
                )
            if self._read_call is not None and not await self._relay_once(
                session, provider_client=provider_client, continuation=True
            ):
                raise CodexResponsesRejected(
                    "Managed tool turn has no continuation receipt"
                )

        async def execute_checked(call: CodexReadOnlyCall) -> str:
            evidence = self._read_call
            if (
                self._read_started
                or evidence is None
                or call.tool != spec.name
                or call.call_id != evidence.get("call_id")
                or canonical(call.arguments)
                != canonical(tool_arguments(evidence.get("arguments")))
            ):
                raise CodexResponsesRejected(
                    "Native call does not match App provider evidence"
                )
            self._read_started = True
            await self._require_live()
            result = await execute(call)
            await self._require_live()
            if (
                not isinstance(result, str)
                or not result
                or len(result.encode()) > 32 * 1024
            ):
                raise CodexResponsesRejected("Managed tool returned an invalid result")
            self._read_result = result
            return result

        try:
            async with asyncio.TaskGroup() as group:
                provider_task = group.create_task(relay())
                await native.open_tool_thread(
                    model=self._candidate.model.model_id,
                    tool=CodexReadOnlyTool(
                        spec.name, spec.description, spec.input_schema
                    ),
                )
                result = await native.run_tool_turn(
                    text, execute=execute_checked, on_delta=on_delta
                )
                if result.status != "completed":
                    provider_task.cancel()
            return result
        finally:
            await native.aclose()
