"""Meter an OpenCode guest's text-only Chat Completions exchange."""

from __future__ import annotations

import asyncio
import json
import math
from collections.abc import Awaitable, Callable
from contextlib import aclosing, asynccontextmanager
from uuid import NAMESPACE_URL, UUID, uuid5

import httpx

from backend.core.ai_protocol.errors import ReviewCancelledError
from backend.core.ai_protocol.models import (
    ResolvedModel,
    StopReason,
    UnifiedMessage,
    UnifiedRequest,
)
from backend.core.ai_protocol.registry import get_adapter
from backend.core.log_sanitizer import sensitive_log_scope
from backend.services.ai_reviewer.unified_client import UnifiedAIClient
from backend.services.ai_usage_service import ProviderUsageMeter
from backend.services.billing_context import BillingContext, get_billing_context
from backend.services.opencode_acp_contract import OpenCodeError
from sandboxer.src.sakura_ai_sandboxer.opencode_profile import OPENCODE_RELAY_MODEL

_ALIAS = OPENCODE_RELAY_MODEL.split("/", 1)[1]
_TOKEN_FIELDS = frozenset({"input_tokens", "output_tokens"})
_MAX_MESSAGE_BYTES = 512 * 1024
_FINISH_REASONS = {
    StopReason.END_TURN: "stop",
    StopReason.MAX_TOKENS: "length",
    StopReason.REFUSAL: "content_filter",
}


class _ReadObservedStream(httpx.AsyncByteStream):
    def __init__(self, source: httpx.AsyncByteStream, on_read):
        self._source = source
        self._on_read = on_read

    async def __aiter__(self):
        async for chunk in self._source:
            if chunk:
                await self._on_read()
            yield chunk

    async def aclose(self):
        await self._source.aclose()


class _ReadObservedClient:
    """Observe wire reads before an adapter buffers or filters SSE lines."""

    def __init__(self, client: httpx.AsyncClient, on_read):
        self._client = client
        self._on_read = on_read

    @asynccontextmanager
    async def stream(self, *args, **kwargs):
        async with self._client.stream(*args, **kwargs) as response:
            if isinstance(response.stream, httpx.AsyncByteStream):
                response.stream = _ReadObservedStream(response.stream, self._on_read)
            yield response


def _text_message(value: object) -> UnifiedMessage:
    if (
        not isinstance(value, dict)
        or value.keys() != {"role", "content"}
        or value["role"] not in ("system", "user", "assistant")
    ):
        raise OpenCodeError("opencode_provider_message_denied")
    content = value["content"]
    if (
        isinstance(content, list)
        and content
        and all(
            isinstance(part, dict)
            and part.keys() == {"type", "text"}
            and part["type"] == "text"
            and isinstance(part["text"], str)
            for part in content
        )
    ):
        content = "".join(part["text"] for part in content)
    if not isinstance(content, str):
        raise OpenCodeError("opencode_provider_message_denied")
    return UnifiedMessage(role=value["role"], content=content)


def _admit_request(payload: dict, candidate: ResolvedModel) -> UnifiedRequest:
    if not isinstance(payload, dict):
        raise OpenCodeError("opencode_provider_request_denied")
    options = payload.get("stream_options", {})
    max_tokens = payload.get("max_tokens")
    messages = payload.get("messages")
    if (
        payload.keys() - {"model", "messages", "stream", "max_tokens", "stream_options"}
        or payload.get("model") != _ALIAS
        or payload.get("stream") is not True
        or type(max_tokens) is not int
        or not 0 < max_tokens <= candidate.model.max_output_tokens
        or not isinstance(options, dict)
        or options.keys() - {"include_usage"}
        or options.get("include_usage", True) is not True
        or not isinstance(messages, list)
        or not messages
    ):
        raise OpenCodeError("opencode_provider_request_denied")
    unified = [_text_message(message) for message in messages]
    try:
        size = sum(len((message.content or "").encode()) for message in unified)
    except UnicodeEncodeError:
        raise OpenCodeError("opencode_provider_message_denied") from None
    if size > _MAX_MESSAGE_BYTES or not any(
        message.role == "user" and message.content for message in unified
    ):
        raise OpenCodeError("opencode_provider_message_denied")
    return UnifiedRequest(
        model=candidate.model.model_id,
        messages=unified,
        max_tokens=max_tokens,
        stream=True,
        include_stream_usage=candidate.model.capabilities.stream_usage,
    )


class OpenCodeProviderCall:
    """One host-issued permit and durable provider attempt for a native prompt."""

    def __init__(
        self,
        candidate: ResolvedModel,
        *,
        invocation_id: UUID,
        billing: BillingContext,
        check_live: Callable[[], Awaitable[bool]],
        cancel_event: asyncio.Event,
        read_idle: float,
    ):
        capabilities = candidate.model.capabilities
        if (
            not isinstance(invocation_id, UUID)
            or not billing.operation_id
            or billing.feature not in {"agent", "chat"}
            or not candidate.account_id
            or not capabilities.chat
            or not capabilities.streaming
            or not capabilities.token_usage
            or type(read_idle) not in (float, int)
            or not math.isfinite(read_idle)
            or read_idle <= 0
        ):
            raise ValueError("Invalid OpenCode provider scope")
        self._candidate = candidate
        self._billing = billing
        self._check_live = check_live
        self._cancel = cancel_event
        self._read_idle = read_idle
        self.call_id = str(
            uuid5(
                NAMESPACE_URL,
                f"sakura:opencode:{billing.feature}:{billing.operation_id}:{invocation_id.hex}",
            )
        )
        self._used = False

    async def _require_live(self) -> None:
        if (
            self._cancel.is_set()
            or get_billing_context() != self._billing
            or await self._check_live() is not True
            or self._cancel.is_set()
        ):
            raise ReviewCancelledError("OpenCode provider ownership was lost")

    async def run(
        self,
        payload: dict,
        *,
        client: httpx.AsyncClient,
        emit: Callable[[bytes], Awaitable[None]],
        emit_read_progress: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        candidate = self._candidate
        request = _admit_request(payload, candidate)
        await self._require_live()
        if self._used:
            raise OpenCodeError("opencode_provider_call_already_used")
        self._used = True
        family = candidate.effective_protocol
        adapter = get_adapter(family)

        async def on_read() -> None:
            assert emit_read_progress is not None
            await self._require_live()
            await emit_read_progress()

        upstream = (
            _ReadObservedClient(client, on_read)
            if emit_read_progress is not None
            else client
        )

        async def chunk(choices: list, **extra) -> None:
            await self._require_live()
            value = {
                "id": self.call_id,
                "object": "chat.completion.chunk",
                "created": 0,
                "model": _ALIAS,
                "choices": choices,
                **extra,
            }
            await emit(
                b"data: " + json.dumps(value, ensure_ascii=True).encode() + b"\n\n"
            )

        async def observe() -> None:
            with sensitive_log_scope(
                candidate.credential, *candidate.endpoint.extra_headers.values()
            ):
                async with ProviderUsageMeter(
                    call_id=self.call_id,
                    provider_id=candidate.provider.id,
                    account_id=candidate.account_id,
                    model_id=candidate.model.model_id,
                    protocol_family=family.value,
                    call_kind="chat_stream",
                    role="agent_team" if self._billing.feature == "agent" else "main",
                    logical_call_id=self.call_id,
                ) as meter:
                    meter.usage_complete = False
                    terminal = None
                    emitted_text = False
                    await self._require_live()
                    async with aclosing(
                        adapter.stream(
                            upstream,
                            candidate.endpoint,
                            candidate.credential,
                            request,
                            timeout=self._read_idle,
                        )
                    ) as events:
                        async for event in events:
                            await self._require_live()
                            if event.usage is not None:
                                meter.usage = (
                                    event.usage
                                    if meter.usage is None
                                    else meter.usage.merge_snapshot(event.usage)
                                )
                                meter.usage_complete = (
                                    _TOKEN_FIELDS <= meter.usage.reported_fields
                                )
                            if event.type == "done":
                                terminal = _FINISH_REASONS.get(
                                    event.stop_reason or StopReason.END_TURN
                                )
                                break
                            if event.type == "text_delta" and event.text:
                                await chunk(
                                    [
                                        {
                                            "index": 0,
                                            "delta": {
                                                "role": "assistant",
                                                "content": event.text,
                                            },
                                            "finish_reason": None,
                                        }
                                    ]
                                )
                                emitted_text = True
                            if (
                                event.type in {"tool_call_delta", "error"}
                                or event.tool_call
                            ):
                                raise OpenCodeError("opencode_provider_response_denied")
                    if terminal is None:
                        raise OpenCodeError("opencode_provider_terminal_missing")
                    if terminal == "stop" and not emitted_text:
                        raise OpenCodeError("opencode_provider_empty_response")
                await chunk([{"index": 0, "delta": {}, "finish_reason": terminal}])
                if meter.usage_complete:
                    usage = meter.usage
                    await chunk(
                        [],
                        usage={
                            "prompt_tokens": usage.input_tokens,
                            "completion_tokens": usage.output_tokens,
                            "total_tokens": usage.input_tokens + usage.output_tokens,
                        },
                    )
                await self._require_live()
                await emit(b"data: [DONE]\n\n")

        await UnifiedAIClient._await_with_cancel(observe(), self._cancel)
