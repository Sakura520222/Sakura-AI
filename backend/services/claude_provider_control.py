"""Run a lease-owned Claude text turn with App-metered Anthropic egress."""

from __future__ import annotations

import asyncio
import hashlib
import math
from collections.abc import Awaitable, Callable
from copy import deepcopy
from uuid import NAMESPACE_URL, uuid4, uuid5

import httpx

from backend.core.ai_protocol.models import ResolvedModel
from backend.core.config import get_settings
from backend.models import database
from backend.services.agent_team.sandbox_client import (
    SandboxExecutionRunner,
    SandboxRemoteError,
)
from backend.services.agent_team.subagents import drain_cleanup
from backend.services.billing_context import get_billing_context
from backend.services.chat_execution_scope import (
    ChatExecutionScope,
    native_chat_turn_is_live,
)
from backend.services.claude_code_contract import (
    ClaudeCodeAdapter,
    ClaudeCodeError,
    ClaudeCodeLaunch,
    ClaudeCodeResult,
)
from backend.services.claude_messages_relay import ClaudeMessagesRelay
from backend.services.claude_sandbox_transport import SandboxClaudeSession
from backend.services.codex_registration_authority import CodexRegistrationAuthority
from backend.services.managed_agent_scope import managed_agent_task_is_live
from backend.services.runtime_catalog import RuntimePin
from backend.services.sandbox_initialization import SandboxBackendConnection
from backend.services.service_execution_capacity import ExecutionOwnership
from sandboxer.src.sakura_ai_sandboxer.claude_enrollment import (
    CLAUDE_BACKEND,
    CLAUDE_CLI_VERSION,
    claude_provider_call_id,
)


def _prompt_matches(payload: dict, prompt: str) -> bool:
    messages = payload.get("messages")
    if not isinstance(messages, list) or len(messages) != 1:
        return False
    message = messages[0]
    if not isinstance(message, dict) or message.get("role") != "user":
        return False
    content = message.get("content")
    if isinstance(content, str):
        return content == prompt
    # Claude may attach text reminders. Only the App's bound prompt leaves
    # the host, and native tool or image blocks are outside this route.
    return (
        isinstance(content, list)
        and all(
            isinstance(block, dict)
            and block.get("type") == "text"
            and isinstance(block.get("text"), str)
            for block in content
        )
        and sum(block["text"] == prompt for block in content) == 1
    )


class ClaudeProviderControl:
    def __init__(
        self,
        runner: SandboxExecutionRunner,
        *,
        task_id: int | None = None,
        execution_round: int | None = None,
        owner: ExecutionOwnership,
        candidate: ResolvedModel,
        image_digest: str,
        authority: CodexRegistrationAuthority,
        chat: ChatExecutionScope | None = None,
        runtime_pin: RuntimePin | None = None,
        read_idle: float | None = None,
        session_factory=None,
    ) -> None:
        billing = get_billing_context()
        if read_idle is None:
            read_idle = get_settings().ai_api_timeout_seconds
        if (
            billing is None
            or billing.user_id is None
            or billing.feature != owner.feature
            or billing.operation_id != owner.operation_id
            or not math.isfinite(read_idle)
            or read_idle <= 0
        ):
            raise ClaudeCodeError("claude_managed_scope_denied")
        if chat is None:
            allowed = (
                owner.feature == "agent"
                and type(task_id) is int
                and task_id > 0
                and billing.source.get("agent_task_id") == task_id
                and type(execution_round) is int
                and execution_round >= 0
                and runtime_pin is None
            )
        else:
            host, separator, digest = image_digest.partition("@")
            allowed = (
                owner.feature == "chat"
                and task_id is None
                and execution_round is None
                and chat.approval_mode == "ask"
                and billing.user_id == chat.user_id
                and billing.operation_id == chat.turn_id
                and billing.source.get("chat_turn_id") == chat.turn_id
                and billing.source.get("chat_conversation_id") == chat.conversation_id
                and bool(host and separator)
                and runtime_pin is not None
                and runtime_pin.identity.backend == "claude_code"
                and runtime_pin.identity.digest == digest
            )
        if not allowed:
            raise ClaudeCodeError("claude_managed_scope_denied")
        self._runner = runner
        self._billing = billing
        self._owner = owner
        self._task_id = task_id
        self._execution_round = execution_round
        self._chat = chat
        self._pin = runtime_pin.model_dump(mode="json") if runtime_pin else None
        self._model_option_id = None
        if chat is not None:
            from backend.services.chat_service import chat_model_option_id

            self._model_option_id = chat_model_option_id(candidate)
        self._candidate = deepcopy(candidate)
        self._authority = authority
        self._session_factory = session_factory or database.async_session
        self._read_idle = float(read_idle)
        self._native_id = uuid4()
        carrier = (
            f"chat:{chat.conversation_id}:{chat.turn_id}"
            if chat is not None
            else f"task:{task_id}:{execution_round}"
        )
        request = uuid5(
            NAMESPACE_URL, f"sakura:claude-session:{billing.operation_id}:{carrier}"
        )
        self._scope = {
            "backend": CLAUDE_BACKEND,
            "request_id": request.hex,
            "workspace_key": runner.workspace_key,
            "image_digest": image_digest,
            "lease_fingerprint": hashlib.sha256(owner.token.encode()).hexdigest(),
            "model_id": candidate.model.model_id,
            "read_idle_seconds": self._read_idle,
            "claude_session_id": str(self._native_id),
        }
        if chat is None:
            self._scope.update(task_id=task_id, execution_round=execution_round)
        else:
            self._scope["chat"] = {
                "conversation_id": chat.conversation_id,
                "turn_id": chat.turn_id,
            }
        self._wire = SandboxBackendConnection(
            runner,
            backend=CLAUDE_BACKEND,
            isolation_id=request,
            image_digest=image_digest,
            registration=self._scope,
        )
        self._call_id = claude_provider_call_id(carrier, request.hex)
        self._started = False
        self._session_admitted = False

    async def _live(self) -> bool:
        if self._chat is not None:
            assert self._pin is not None and self._model_option_id is not None
            return await native_chat_turn_is_live(
                self._chat,
                self._owner,
                workspace_key=self._runner.workspace_key,
                runtime_pin=self._pin,
                model_option_id=self._model_option_id,
                session_factory=self._session_factory,
                session_id=str(self._native_id) if self._session_admitted else None,
            )
        assert self._task_id is not None and self._execution_round is not None
        return await managed_agent_task_is_live(
            self._runner,
            self._owner,
            task_id=self._task_id,
            execution_round=self._execution_round,
            user_id=self._billing.user_id,
            session_factory=self._session_factory,
        )

    async def _require_live(self) -> None:
        if get_billing_context() != self._billing or not await self._live():
            raise ClaudeCodeError("claude_managed_scope_denied")

    def open(self, launch: ClaudeCodeLaunch) -> SandboxClaudeSession:
        if (
            launch.session_id != str(self._native_id)
            or launch.model != self._candidate.model.model_id
            or launch.cli_version != CLAUDE_CLI_VERSION
        ):
            raise ClaudeCodeError("claude_managed_scope_denied")
        return SandboxClaudeSession(self._wire, launch)

    async def _serve_provider(
        self,
        relay: ClaudeMessagesRelay,
        prompt: str,
        provider_client: httpx.AsyncClient,
        native_ready: asyncio.Event,
    ) -> None:
        while True:
            await self._require_live()
            request = await self._wire.pending_provider_call()
            if request != {"state": "pending"}:
                break
            await asyncio.sleep(0.05)
        payload = request.get("payload")
        if (
            request.get("state") != "ready"
            or request.get("call_id") != self._call_id
            or type(request.get("next_sequence")) is not int
            or request["next_sequence"] != 0
            or not isinstance(payload, dict)
            or payload.get("model") != self._candidate.model.model_id
            or payload.get("stream") is not True
            or payload.get("tools") not in (None, [])
            or not _prompt_matches(payload, prompt)
        ):
            raise ClaudeCodeError("claude_managed_provider_unverified")
        await native_ready.wait()
        await self._require_live()
        sequence = 0

        async def publish(kind: str, event: dict | None = None) -> None:
            nonlocal sequence
            frame = {"call_id": self._call_id, "sequence": sequence, "kind": kind}
            if event is not None:
                frame["event"] = event
            while True:
                reply = await self._wire.publish_provider_frame(frame)
                if type(reply.get("sequence")) is not int:
                    raise ClaudeCodeError("claude_managed_provider_unverified")
                if reply == {"state": "accepted", "sequence": sequence}:
                    sequence += 1
                    return
                if reply != {"state": "pending", "sequence": sequence}:
                    raise ClaudeCodeError("claude_managed_provider_unverified")
                await asyncio.sleep(0.025)

        async def emit(event: dict) -> None:
            await publish("event", event)

        async def read_progress() -> None:
            await publish("progress")

        await relay.initial(
            prompt, client=provider_client, emit=emit, emit_progress=read_progress
        )
        await publish("completed")

    async def run(
        self,
        prompt: str,
        *,
        provider_client: httpx.AsyncClient,
        cancel_event: asyncio.Event,
        on_text: Callable[[str], Awaitable[None]] | None = None,
        on_session: Callable[[str], Awaitable[None]] | None = None,
    ) -> ClaudeCodeResult:
        if self._started:
            raise ClaudeCodeError("claude_managed_turn_already_started")
        self._started = True
        await self._require_live()
        if cancel_event.is_set():
            raise asyncio.CancelledError
        relay = ClaudeMessagesRelay(
            execution_id=self._call_id,
            billing=self._billing,
            candidate=self._candidate,
            check_live=self._live,
            cancel_event=cancel_event,
            read_timeout=self._read_idle,
        )
        # The daemon observes bytes from both the SDK and the provider stream.
        adapter = ClaudeCodeAdapter(
            self,
            model=self._candidate.model.model_id,
            cli_version=CLAUDE_CLI_VERSION,
            read_idle_seconds=None,
        )
        grant = self._authority.issue(self._scope, self._live)
        native_ready = asyncio.Event()

        async def admit_session(session_id: str) -> None:
            await self._require_live()
            if on_session is not None:
                await on_session(session_id)
            self._session_admitted = True
            await self._require_live()
            native_ready.set()

        native = asyncio.create_task(
            adapter.run(
                prompt,
                on_text=on_text,
                on_session=admit_session,
                cancel_event=cancel_event,
                session_id=self._native_id,
            )
        )
        provider = asyncio.create_task(
            self._serve_provider(relay, prompt, provider_client, native_ready)
        )

        async def cleanup() -> None:
            try:
                for task in (native, provider):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(native, provider, return_exceptions=True)
                await self._wire.aclose()
            finally:
                self._authority.revoke(grant)

        try:
            done, _ = await asyncio.wait(
                (native, provider), return_when=asyncio.FIRST_COMPLETED
            )
            if native not in done:
                try:
                    await provider
                except SandboxRemoteError as error:
                    if error.code == "REQUEST_CONFLICT":
                        # Let the native reader report why the daemon closed it.
                        await native
                    raise
            result = await native
            await provider
        except BaseException as error:
            try:
                await drain_cleanup(cleanup())
            except Exception:
                error.add_note("claude_cleanup_failed")
            raise
        await drain_cleanup(cleanup())
        return result
