"""Metering contract for an independently authenticated Codex Responses lane.

This module has no HTTP route, sandbox binding, credentials or provider client.
Only a trusted backend caller may supply the stream factory and ownership check.
"""

from __future__ import annotations

import asyncio
import math
import re
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import aclosing
from dataclasses import dataclass
from typing import TYPE_CHECKING
from uuid import NAMESPACE_URL, uuid5

from backend.core.ai_protocol.errors import ReviewCancelledError
from backend.core.ai_protocol.models import (
    ProtocolFamily,
    ResolvedModel,
    UnifiedUsage,
    usage_from_mapping,
)
from backend.core.config import get_settings
from backend.services.ai_reviewer.unified_client import UnifiedAIClient
from backend.services.ai_usage_service import ProviderUsageMeter
from backend.services.billing_context import BillingContext, get_billing_context
from sandboxer.src.sakura_ai_sandboxer.codex_tool_policy import CodexChatScope

if TYPE_CHECKING:
    import httpx

    from sandboxer.src.sakura_ai_sandboxer.codex_tool_policy import CodexReadToolSpec

_SCOPE_ID = re.compile(r"[a-zA-Z0-9_.-]{1,128}")
# Upstream response IDs are opaque values, never routes or billing IDs.
_PROVIDER_RESPONSE_ID = re.compile(r"[!-~]{1,256}")
_MAX_TOKENS = 2**63 - 1


class CodexResponsesRejected(RuntimeError):
    """The call scope or provider terminal evidence cannot be established."""


@dataclass(frozen=True, slots=True)
class CodexResponsesIdentity:
    task_id: int | None
    session_id: str
    request_id: str
    model_id: str
    chat: CodexChatScope | None = None

    def matches_billing(self, billing: BillingContext) -> bool:
        if self.chat is None:
            return (
                type(self.task_id) is int
                and self.task_id > 0
                and billing.feature == "agent"
                and billing.source.get("agent_task_id") == self.task_id
            )
        return (
            isinstance(self.chat, CodexChatScope)
            and self.task_id is None
            and billing.feature == "chat"
            and billing.operation_id == self.chat.turn_id
            and billing.source.get("chat_turn_id") == self.chat.turn_id
            and billing.source.get("chat_conversation_id") == self.chat.conversation_id
        )


class CodexResponsesCall:
    """One durable provider attempt for an already admitted task and model."""

    def __init__(
        self,
        identity: CodexResponsesIdentity,
        *,
        billing: BillingContext,
        provider_id: str,
        account_id: str,
        check_live: Callable[[], Awaitable[bool]],
        cancel_event: asyncio.Event,
        read_timeout: float | None = None,
    ) -> None:
        if (
            not _SCOPE_ID.fullmatch(identity.session_id)
            or not _SCOPE_ID.fullmatch(identity.request_id)
            or not identity.model_id
            or not provider_id
            or not account_id
            or not identity.matches_billing(billing)
        ):
            raise ValueError("Invalid Codex Responses scope")
        if read_timeout is None:
            read_timeout = get_settings().ai_api_timeout_seconds
        if not math.isfinite(read_timeout) or read_timeout <= 0:
            raise ValueError("Codex Responses requires positive read inactivity")
        self._identity = identity
        self._billing = billing
        self._provider_id = provider_id
        self._account_id = account_id
        self._check_live = check_live
        self._cancel_event = cancel_event
        self._read_timeout = read_timeout
        # The worker assigns IDs; an untrusted request cannot create a new
        # allowed attempt by inventing a new request key or choosing a model.
        carrier = (
            f"chat:{identity.chat.conversation_id}:{identity.chat.turn_id}"
            if identity.chat is not None
            else str(identity.task_id)
        )
        self._call_id = str(
            uuid5(
                NAMESPACE_URL,
                f"sakura:codex-responses:{billing.operation_id}:{carrier}"
                f":{identity.session_id}:{identity.request_id}",
            )
        )
        self._used = False

    async def run_provider(
        self,
        identity: CodexResponsesIdentity,
        *,
        candidate: ResolvedModel,
        client: httpx.AsyncClient,
        payload: dict,
        emit: Callable[[dict], Awaitable[None]],
        emit_read_progress: Callable[[], Awaitable[None]] | None = None,
        read_tool: CodexReadToolSpec | None = None,
        prefix_count: int | None = None,
    ) -> None:
        from backend.services.codex_responses_upstream import (
            open_codex_responses,
            prepare_codex_responses_request,
        )

        if (
            candidate.account_id != self._account_id
            or candidate.provider.id != self._provider_id
            or candidate.model.model_id != self._identity.model_id
            or not candidate.model.capabilities.token_usage
            or read_tool is not None
            and not candidate.model.capabilities.tools
        ):
            raise CodexResponsesRejected(
                "Managed Responses provider route does not match"
            )
        body = prepare_codex_responses_request(
            candidate, payload, read_tool=read_tool, prefix_count=prefix_count
        )
        await self.run(
            identity,
            open_frames=lambda: open_codex_responses(
                client,
                candidate,
                body,
                read_timeout=self._read_timeout,
                read_tool=read_tool if prefix_count is None else None,
            ),
            emit=emit,
            emit_read_progress=emit_read_progress,
        )

    async def run(
        self,
        identity: CodexResponsesIdentity,
        *,
        open_frames: Callable[[], AsyncGenerator[dict | None]],
        emit: Callable[[dict], Awaitable[None]],
        emit_read_progress: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        if identity != self._identity or get_billing_context() != self._billing:
            raise CodexResponsesRejected("Codex Responses scope does not match")
        await self._require_live()
        if self._used:
            raise CodexResponsesRejected("Codex Responses request was already used")
        self._used = True

        async def observe() -> None:
            async with ProviderUsageMeter(
                call_id=self._call_id,
                provider_id=self._provider_id,
                account_id=self._account_id,
                model_id=identity.model_id,
                protocol_family=ProtocolFamily.OPENAI_RESPONSES.value,
                call_kind="chat_stream",
                role="main" if identity.chat is not None else "agent_team",
                logical_call_id=self._call_id,
            ) as meter:
                meter.usage_complete = False
                await self._require_live()
                response_id = None
                async with aclosing(open_frames()) as frames:
                    while True:
                        try:
                            async with asyncio.timeout(self._read_timeout):
                                event = await anext(frames)
                        except StopAsyncIteration:
                            raise CodexResponsesRejected(
                                "Codex Responses stream has no terminal evidence"
                            ) from None
                        if event is None:
                            await self._require_live()
                            if emit_read_progress is not None:
                                await emit_read_progress()
                            continue
                        if not isinstance(event, dict):
                            raise CodexResponsesRejected(
                                "Invalid provider Responses event"
                            )
                        event_type = event.get("type")
                        if not isinstance(event_type, str):
                            raise CodexResponsesRejected(
                                "Invalid provider Responses event"
                            )
                        if event_type in {"response.created", "response.completed"}:
                            response = event.get("response")
                            if (
                                not isinstance(response, dict)
                                or response.get("model") != identity.model_id
                            ):
                                raise CodexResponsesRejected(
                                    "Codex Responses provider model does not match"
                                )
                            current_id = response.get("id")
                            if not isinstance(
                                current_id, str
                            ) or not _PROVIDER_RESPONSE_ID.fullmatch(current_id):
                                raise CodexResponsesRejected(
                                    "Codex Responses provider identity is missing"
                                )
                            if event_type == "response.created":
                                if response_id is not None:
                                    raise CodexResponsesRejected(
                                        "Codex Responses stream contains multiple responses"
                                    )
                                response_id = current_id
                            else:
                                if (
                                    response_id != current_id
                                    or response.get("status") != "completed"
                                ):
                                    raise CodexResponsesRejected(
                                        "Codex Responses terminal identity does not match"
                                    )
                                meter.usage, meter.usage_complete = _provider_usage(
                                    response.get("usage")
                                )
                                break
                        if event_type in (
                            "response.failed",
                            "response.incomplete",
                            "error",
                        ):
                            raise CodexResponsesRejected(
                                "Codex Responses provider failed"
                            )
                        if response_id is None or not event_type.startswith(
                            "response."
                        ):
                            raise CodexResponsesRejected(
                                "Invalid provider Responses event"
                            )
                        await self._require_live()
                        await emit(event)
            # The caller never sees a completed stream before metering has
            # persisted the actual result or its pending reconciliation row.
            await self._require_live()
            await emit(event)

        await UnifiedAIClient._await_with_cancel(observe(), self._cancel_event)

    async def _require_live(self) -> None:
        if (
            self._cancel_event.is_set()
            or await self._check_live() is not True
            or self._cancel_event.is_set()
        ):
            raise ReviewCancelledError("Codex Responses scope is no longer authorized")


def _provider_usage(value: object) -> tuple[UnifiedUsage | None, bool]:
    """Project only provider-generated Responses counters and preserve unknowns."""
    if not isinstance(value, dict):
        return None, False
    usage = {}
    for key in ("input_tokens", "output_tokens", "total_tokens"):
        counter = value.get(key)
        if type(counter) is int and 0 <= counter <= _MAX_TOKENS:
            usage[key] = counter
    complete = "input_tokens" in usage and "output_tokens" in usage
    if "total_tokens" in value and (
        "total_tokens" not in usage
        or usage["total_tokens"]
        != usage.get("input_tokens", 0) + usage.get("output_tokens", 0)
    ):
        complete = False
    for parent, detail in (("input", "cached_tokens"), ("output", "reasoning_tokens")):
        key = f"{parent}_tokens_details"
        raw = value.get(key)
        counter = raw.get(detail) if isinstance(raw, dict) else None
        if type(counter) is int and 0 <= counter <= usage.get(f"{parent}_tokens", -1):
            usage[key] = {detail: counter}
        else:
            complete = False
    return usage_from_mapping(usage), complete
