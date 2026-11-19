"""Run one owned OpenCode ACP turn through sandboxd and the usage meter."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import math
from collections.abc import Awaitable, Callable
from uuid import NAMESPACE_URL, UUID, uuid5

import httpx

from backend.core.ai_protocol.models import ResolvedModel
from backend.core.config import get_settings
from backend.models import database
from backend.models.chat_models import ChatTurn
from backend.services.agent_team.sandbox_client import SandboxExecutionRunner
from backend.services.billing_context import get_billing_context
from backend.services.chat_execution_scope import ChatExecutionScope, active_chat_turn
from backend.services.codex_registration_authority import CodexRegistrationAuthority
from backend.services.managed_agent_scope import managed_agent_task_is_live
from backend.services.opencode_acp_contract import (
    OpenCodeAdapter,
    OpenCodeError,
    OpenCodeLaunch,
    TextSink,
)
from backend.services.opencode_provider_relay import OpenCodeProviderCall
from backend.services.runtime_catalog import RuntimePin
from backend.services.sandbox_initialization import SandboxBackendConnection
from backend.services.service_execution_capacity import ExecutionOwnership
from sandboxer.src.sakura_ai_sandboxer.opencode_profile import (
    OPENCODE_RELAY_MODEL,
    OPENCODE_RELAY_PORT,
    OpenCodeProviderRelay,
    chat_provider_call_id,
    provider_call_id,
)


class OpenCodeProviderControl:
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
        if billing is None or billing.operation_id != owner.operation_id:
            raise OpenCodeError("opencode_managed_scope_denied")
        if chat is None:
            allowed = (
                type(task_id) is int
                and task_id > 0
                and type(execution_round) is int
                and execution_round >= 0
                and owner.feature == billing.feature == "agent"
                and billing.source.get("agent_task_id") == task_id
                and runtime_pin is None
            )
        else:
            host, separator, digest = image_digest.partition("@")
            allowed = (
                task_id is None
                and execution_round is None
                and owner.feature == billing.feature == "chat"
                and billing.user_id == chat.user_id
                and billing.operation_id == chat.turn_id
                and billing.source.get("chat_turn_id") == chat.turn_id
                and billing.source.get("chat_conversation_id") == chat.conversation_id
                and chat.approval_mode == "ask"
                and bool(host and separator)
                and runtime_pin is not None
                and runtime_pin.identity.backend == "opencode"
                and runtime_pin.identity.digest == digest
            )
        if not allowed or not math.isfinite(read_idle) or read_idle <= 0:
            raise OpenCodeError("opencode_managed_scope_denied")
        self._runner = runner
        self._billing = billing
        self._owner = owner
        self._task = task_id
        self._round = execution_round
        self._chat = chat
        self._pin = runtime_pin.model_dump(mode="json") if runtime_pin else None
        self._model_option_id = None
        if chat is not None:
            from backend.services.chat_service import chat_model_option_id

            self._model_option_id = chat_model_option_id(candidate)
        self._factory = session_factory or database.async_session
        self._candidate = copy.deepcopy(candidate)
        self._authority = authority
        self._read_idle = float(read_idle)
        self._relay = OpenCodeProviderRelay(
            OPENCODE_RELAY_PORT,
            candidate.model.context_window_tokens,
            candidate.model.max_output_tokens,
        )
        carrier = (
            f"chat:{chat.conversation_id}:{chat.turn_id}"
            if chat
            else f"{task_id}:{execution_round}"
        )
        request = uuid5(
            NAMESPACE_URL, f"sakura:opencode-session:{billing.operation_id}:{carrier}"
        )
        self._scope = {
            "backend": "opencode_acp",
            "request_id": request.hex,
            "workspace_key": runner.workspace_key,
            "image_digest": image_digest,
            "lease_fingerprint": hashlib.sha256(owner.token.encode()).hexdigest(),
            "model_id": candidate.model.model_id,
            "read_idle_seconds": self._read_idle,
            "opencode_limits": {
                "context_tokens": self._relay.context_tokens,
                "output_tokens": self._relay.output_tokens,
            },
        }
        if chat is not None:
            self._scope["chat"] = {
                "conversation_id": chat.conversation_id,
                "turn_id": chat.turn_id,
            }
            self._call_id = chat_provider_call_id(
                chat.conversation_id, chat.turn_id, request.hex
            )
        else:
            assert task_id is not None and execution_round is not None
            self._scope.update(task_id=task_id, execution_round=execution_round)
            self._call_id = provider_call_id(task_id, execution_round, request.hex)
        self._wire = SandboxBackendConnection(
            runner,
            backend="opencode_acp",
            isolation_id=request,
            image_digest=image_digest,
            registration=self._scope,
        )
        self._started = False

    async def _live(self, *, require_session: bool = False) -> bool:
        if self._chat is not None:
            if self._factory is None or self._pin is None:
                return False
            async with self._factory() as db:
                scope = (
                    active_chat_turn(self._chat, self._owner)
                    .where(
                        ChatTurn.runtime_workspace_key == self._runner.workspace_key,
                        ChatTurn.runtime_model_option_id == self._model_option_id,
                    )
                    .with_only_columns(ChatTurn.runtime_pin)
                )
                if require_session:
                    scope = scope.where(ChatTurn.runtime_session_id.is_not(None))
                pin = await db.scalar(scope)
            return pin == self._pin
        assert self._task is not None and self._round is not None
        return await managed_agent_task_is_live(
            self._runner,
            self._owner,
            task_id=self._task,
            execution_round=self._round,
            user_id=self._billing.user_id,
            session_factory=self._factory,
        )

    async def _require_live(self) -> None:
        if get_billing_context() != self._billing or not await self._live():
            raise OpenCodeError("opencode_managed_scope_denied")

    def open(self, launch: OpenCodeLaunch) -> SandboxBackendConnection:
        if (
            launch.isolation_id != self._wire.isolation_id
            or launch.model != OPENCODE_RELAY_MODEL
            or launch.provider_relay != self._relay
        ):
            raise OpenCodeError("opencode_managed_scope_denied")
        return self._wire

    async def _serve_provider(
        self,
        provider_client: httpx.AsyncClient,
        cancel_event: asyncio.Event,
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
            or not await self._live(require_session=True)
        ):
            raise OpenCodeError("opencode_managed_provider_unverified")
        sequence = 0

        async def publish(kind: str, event: dict | None = None) -> None:
            nonlocal sequence
            frame = {"call_id": self._call_id, "sequence": sequence, "kind": kind}
            if event is not None:
                frame["event"] = event
            while True:
                reply = await self._wire.publish_provider_frame(frame)
                if (
                    type(reply.get("sequence")) is not int
                    or reply["sequence"] != sequence
                ):
                    raise OpenCodeError("opencode_managed_provider_unverified")
                if reply == {"state": "accepted", "sequence": sequence}:
                    sequence += 1
                    return
                if reply != {"state": "pending", "sequence": sequence}:
                    raise OpenCodeError("opencode_managed_provider_unverified")
                await asyncio.sleep(0.025)

        async def emit(data: bytes) -> None:
            if data == b"data: [DONE]\n\n":
                await publish("completed")
            else:
                await publish("event", json.loads(data[6:]))

        async def read_progress() -> None:
            await publish("progress")

        call = OpenCodeProviderCall(
            self._candidate,
            invocation_id=UUID(self._call_id),
            billing=self._billing,
            check_live=self._live,
            cancel_event=cancel_event,
            read_idle=self._read_idle,
        )
        await call.run(
            payload, client=provider_client, emit=emit, emit_read_progress=read_progress
        )

    async def run(
        self,
        prompt: str,
        *,
        provider_client: httpx.AsyncClient,
        cancel_event: asyncio.Event,
        on_text: TextSink | None = None,
        on_session: Callable[[str], Awaitable[None]] | None = None,
    ):
        if self._started:
            raise OpenCodeError("opencode_managed_turn_already_started")
        self._started = True
        await self._require_live()
        if cancel_event.is_set():
            raise asyncio.CancelledError
        grant = self._authority.issue(self._scope, self._live)
        adapter = OpenCodeAdapter(
            self,
            isolation_id=self._wire.isolation_id,
            model=OPENCODE_RELAY_MODEL,
            read_idle_seconds=self._read_idle,
            provider_relay=self._relay,
        )
        native = asyncio.create_task(
            adapter.run(
                prompt,
                cancel_event=cancel_event,
                on_text=on_text,
                on_session=on_session,
            )
        )
        provider = asyncio.create_task(
            self._serve_provider(provider_client, cancel_event)
        )
        try:
            done, _ = await asyncio.wait(
                (native, provider), return_when=asyncio.FIRST_COMPLETED
            )
            if provider in done:
                await provider
            result = await native
            await provider
            return result
        finally:
            try:
                for task in (native, provider):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(native, provider, return_exceptions=True)
                await self._wire.aclose()
            finally:
                self._authority.revoke(grant)
