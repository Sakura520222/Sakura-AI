"""Private App-side Messages relay for an admitted Claude execution."""

from __future__ import annotations

import asyncio
import json
import math
import re
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from contextlib import aclosing
from copy import deepcopy
from dataclasses import dataclass, field
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, uuid5

import httpx
from jsonschema import Draft202012Validator
from referencing import Registry

from backend.core.ai_protocol.adapters.anthropic_native import AnthropicNativeAdapter
from backend.core.ai_protocol.errors import ReviewCancelledError
from backend.core.ai_protocol.models import (
    ProtocolFamily,
    ResolvedModel,
    usage_from_mapping,
)
from backend.core.config import get_settings
from backend.core.log_sanitizer import sensitive_log_scope
from backend.services.ai_reviewer.unified_client import UnifiedAIClient
from backend.services.ai_usage_service import ProviderUsageMeter
from backend.services.billing_context import BillingContext, get_billing_context

_IDENTIFIER = re.compile(r"[A-Za-z0-9_.-]{1,128}")
_TOOL_NAME = re.compile(r"mcp__sakura_[A-Za-z0-9_]+__[A-Za-z0-9_]+")
_USAGE_KEYS = (
    "input_tokens",
    "output_tokens",
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
)
_EVENT_BYTES = 256 * 1024
_TOOL_BYTES = 32 * 1024
_REQUEST_BYTES = 1024 * 1024
_MAX_COUNTER = 2**53 - 1
CLAUDE_TOOL_DENIAL = "Tool execution was not approved."

Emit = Callable[[dict], Awaitable[None]]


class ClaudeMessagesRejected(RuntimeError):
    """A fixed, private diagnostic for a Messages admission or stream failure."""


@dataclass(frozen=True)
class ClaudeToolSpec:
    name: str
    description: str
    input_schema: dict = field(repr=False)


@dataclass(frozen=True)
class ClaudeToolInvocation:
    tool_use_id: str
    name: str
    arguments: dict = field(repr=False)


@dataclass(frozen=True)
class ClaudeToolResult:
    tool_use_id: str
    content: str = field(repr=False)
    is_error: bool = False


@dataclass
class _ToolCall:
    invocation: ClaudeToolInvocation
    permission_requested: bool = False
    approved: bool = False
    started: bool = False
    result: ClaudeToolResult | None = None


def _bounded_text(value: object, maximum: int, *, empty=False) -> bool:
    if not isinstance(value, str) or (not value and not empty):
        return False
    try:
        return len(value.encode("utf-8")) <= maximum
    except UnicodeError:
        return False


def _unique_fields(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("duplicate JSON fields")
    return value


def _invalid_number(_value):
    raise ValueError("invalid JSON number")


def _decode(data: bytes | str) -> dict:
    try:
        value = json.loads(
            data, object_pairs_hook=_unique_fields, parse_constant=_invalid_number
        )
    except ValueError, RecursionError:
        raise ClaudeMessagesRejected("Malformed Claude Messages frame") from None
    if not isinstance(value, dict):
        raise ClaudeMessagesRejected("Malformed Claude Messages frame")
    return value


def _initial_prompt_matches(messages: list, prompt: str) -> bool:
    if (
        len(messages) != 1
        or not isinstance(message := messages[0], dict)
        or message.get("role") != "user"
    ):
        return False
    content = message.get("content")
    if isinstance(content, str):
        return content == prompt
    # The native client may append text reminders. The admitted prompt is
    # the only text in this envelope that goes to the provider.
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


def _same_arguments(left: dict, right: dict) -> bool:
    try:
        return (
            isinstance(left, dict)
            and json.dumps(left, sort_keys=True, allow_nan=False)
            == json.dumps(right, sort_keys=True, allow_nan=False)
        )
    except TypeError, ValueError, RecursionError:
        return False


async def _frames(chunks: AsyncIterator[bytes]) -> AsyncGenerator[dict | None]:
    """Decode bounded SSE messages, including progress without a semantic event."""
    line = bytearray()
    data = bytearray()
    event_name = b""
    async for chunk in chunks:
        if not chunk:
            continue
        yield None
        parts = chunk.split(b"\n")
        for index, part in enumerate(parts):
            if len(line) + len(data) + len(event_name) + len(part) > _EVENT_BYTES:
                raise ClaudeMessagesRejected("Claude Messages frame exceeds its limit")
            line.extend(part)
            if index == len(parts) - 1:
                continue
            field = bytes(line).removesuffix(b"\r")
            line.clear()
            if field.startswith(b"event:"):
                event_name = field[6:].strip()
            elif field.startswith(b"data:"):
                if data:
                    data.extend(b"\n")
                data.extend(field[5:].removeprefix(b" "))
            elif not field:
                if data:
                    event = _decode(bytes(data))
                    kind = event.get("type")
                    if (
                        not isinstance(kind, str)
                        or not kind.isascii()
                        or (event_name and event_name != kind.encode())
                    ):
                        raise ClaudeMessagesRejected(
                            "Claude Messages event identity does not match"
                        )
                    data.clear()
                    yield event
                event_name = b""


class _Message:
    """Validate one upstream message and its private tool evidence."""

    def __init__(self, model: str, validators: dict[str, Draft202012Validator]) -> None:
        self.model = model
        self.validators = validators
        self.started = False
        self.open_block = None
        self.tool_name = self.tool_use_id = None
        self.index = 0
        self.stop_reason = None
        self.usage = {}
        self.usage_valid = True
        self.final_output = False
        self.calls: dict[str, ClaudeToolInvocation] = {}
        self.argument_fragments = []
        self.argument_bytes = 0
        self.held_frames = []
        self.held_bytes = 0
        self.assistant_content = []
        self.text_fragments = []
        self.text_bytes = 0

    def observe(self, event: dict) -> bool:
        kind = event["type"]
        if kind == "ping":
            return False
        if not self.started:
            self._start(kind, event)
            return False
        if kind == "message_delta" and self.open_block is None and self.index:
            delta = event.get("delta")
            if not isinstance(delta, dict) or self.stop_reason is not None:
                raise ClaudeMessagesRejected("Unexpected Claude Messages delta")
            self.stop_reason = delta.get("stop_reason")
            if self.stop_reason is not None and not isinstance(self.stop_reason, str):
                raise ClaudeMessagesRejected("Unexpected Claude Messages delta")
            self.final_output = (
                self._observe_usage(event.get("usage")) or self.final_output
            )
            return False
        if kind == "message_stop":
            if (
                self.open_block is not None
                or self.stop_reason
                not in {
                    "end_turn",
                    "stop_sequence",
                    "max_tokens",
                    "refusal",
                    "tool_use",
                }
                or (self.stop_reason == "tool_use") != bool(self.calls)
            ):
                raise ClaudeMessagesRejected(
                    "Claude Messages terminal evidence is incomplete"
                )
            return True
        if type(event.get("index")) is not int or event["index"] != self.index:
            raise ClaudeMessagesRejected("Unexpected Claude Messages block")
        if (
            kind == "content_block_start"
            and self.open_block is None
            and self.stop_reason is None
        ):
            self._start_block(event.get("content_block"))
        elif kind == "content_block_delta" and self.open_block is not None:
            self._delta(event.get("delta"))
        elif kind == "content_block_stop" and self.open_block is not None:
            self._close_block()
        else:
            raise ClaudeMessagesRejected("Unexpected Claude Messages block")
        return False

    def _start(self, kind, event):
        message = event.get("message")
        if (
            kind != "message_start"
            or not isinstance(message, dict)
            or message.get("type") != "message"
            or message.get("role") != "assistant"
            or message.get("model") != self.model
            or message.get("content") != []
            or not isinstance(message.get("id"), str)
            or not _IDENTIFIER.fullmatch(message["id"])
        ):
            raise ClaudeMessagesRejected(
                "Claude Messages response identity does not match"
            )
        self.started = True
        self._observe_usage(message.get("usage"))

    def _observe_usage(self, snapshot):
        if snapshot is None:
            return False
        if not isinstance(snapshot, dict):
            self.usage_valid = False
            return False
        server_uses = snapshot.get("server_tool_use")
        if server_uses is not None and (
            not isinstance(server_uses, dict)
            or any(type(n) is not int or n != 0 for n in server_uses.values())
        ):
            raise ClaudeMessagesRejected(
                "Claude Messages reported an unapproved server tool"
            )
        for key in _USAGE_KEYS:
            if key not in snapshot:
                continue
            value = snapshot[key]
            if (
                type(value) is not int
                or not 0 <= value <= _MAX_COUNTER
                or value < self.usage.get(key, 0)
            ):
                self.usage_valid = False
                continue
            self.usage[key] = value
        return "output_tokens" in snapshot

    def _start_block(self, block):
        if not isinstance(block, dict):
            raise ClaudeMessagesRejected("Unsupported Claude Messages content")
        if block.get("type") == "text" and _bounded_text(
            block.get("text"), _EVENT_BYTES, empty=True
        ):
            self.open_block = "text"
            self._text(block["text"])
            return
        tool_name = block.get("name")
        if (
            block.get("type") != "tool_use"
            or not isinstance(tool_name, str)
            or tool_name not in self.validators
            or not isinstance(block.get("id"), str)
            or not _IDENTIFIER.fullmatch(block["id"])
            or not block["id"].startswith("toolu_")
            or block["id"] in self.calls
            or block.get("input") != {}
        ):
            raise ClaudeMessagesRejected("Unapproved Claude Messages tool output")
        self.open_block = "tool_use"
        self.tool_name = tool_name
        self.tool_use_id = block["id"]
        self.argument_fragments.clear()
        self.argument_bytes = 0

    def _delta(self, delta):
        if not isinstance(delta, dict):
            raise ClaudeMessagesRejected("Unsupported Claude Messages content")
        if self.open_block == "text":
            if delta.get("type") == "text_delta" and _bounded_text(
                delta.get("text"), _EVENT_BYTES, empty=True
            ):
                self._text(delta["text"])
                return
            raise ClaudeMessagesRejected("Unsupported Claude Messages text delta")
        fragment = delta.get("partial_json")
        if delta.get("type") != "input_json_delta" or not _bounded_text(
            fragment, _TOOL_BYTES, empty=True
        ):
            raise ClaudeMessagesRejected("Unsupported Claude Messages tool delta")
        self.argument_bytes += len(fragment.encode())
        if self.argument_bytes > _TOOL_BYTES:
            raise ClaudeMessagesRejected(
                "Claude Messages tool arguments exceed their limit"
            )
        self.argument_fragments.append(fragment)

    def _close_block(self):
        if self.open_block == "tool_use":
            assert self.tool_name is not None and self.tool_use_id is not None
            arguments = _decode("".join(self.argument_fragments) or "{}")
            try:
                json.dumps(arguments, allow_nan=False)
                valid = self.validators[self.tool_name].is_valid(arguments)
            except Exception:
                valid = False
            if not valid:
                raise ClaudeMessagesRejected(
                    "Unapproved Claude Messages tool arguments"
                )
            self.calls[self.tool_use_id] = ClaudeToolInvocation(
                self.tool_use_id, self.tool_name, arguments
            )
            self.assistant_content.append(
                {
                    "type": "tool_use",
                    "id": self.tool_use_id,
                    "name": self.tool_name,
                    "input": arguments,
                }
            )
        elif self.validators:
            self.assistant_content.append(
                {"type": "text", "text": "".join(self.text_fragments)}
            )
            self.text_fragments.clear()
        self.index += 1
        self.open_block = None

    def _text(self, fragment):
        if self.validators:
            self.text_bytes += len(fragment.encode())
            if self.text_bytes > _EVENT_BYTES:
                raise ClaudeMessagesRejected("Claude Messages text exceeds its limit")
            self.text_fragments.append(fragment)

    def release(self, event):
        """Hide the entire tool block until the first actual receipt is durable."""
        if self.held_frames or self.open_block == "tool_use":
            self.held_bytes += len(json.dumps(event, separators=(",", ":")))
            if len(self.held_frames) >= 512 or self.held_bytes > _EVENT_BYTES:
                raise ClaudeMessagesRejected(
                    "Claude Messages tool output exceeds its limit"
                )
            self.held_frames.append(event)
            return False
        return True


class ClaudeMessagesRelay:
    """Meter a native turn and accept continuations with exact tool results.

    The trusted controller derives execution_id from durable ownership and
    supplies its live lease check. No native request selects an account, URL,
    message history, action schema, or billing attempt ID.
    """

    def __init__(
        self,
        *,
        execution_id: str,
        billing: BillingContext,
        candidate: ResolvedModel,
        check_live: Callable[[], Awaitable[bool]],
        cancel_event: asyncio.Event,
        tools: tuple[ClaudeToolSpec, ...] = (),
        read_timeout: float | None = None,
    ):
        scope_key = {"agent": "agent_task_id", "chat": "chat_turn_id"}.get(
            billing.feature
        )
        subject = billing.source.get(scope_key) if scope_key else None
        endpoint = candidate.endpoint
        try:
            source = urlsplit(endpoint.base_url)
        except ValueError:
            raise ClaudeMessagesRejected(
                "Invalid Claude Messages execution scope"
            ) from None
        if read_timeout is None:
            read_timeout = get_settings().ai_api_timeout_seconds
        if (
            not isinstance(execution_id, str)
            or not _IDENTIFIER.fullmatch(execution_id)
            or not (
                type(subject) is int
                and subject > 0
                or isinstance(subject, str)
                and _IDENTIFIER.fullmatch(subject)
            )
            or billing.user_id is None
            or candidate.effective_protocol is not ProtocolFamily.ANTHROPIC_NATIVE
            or not candidate.account_id
            or not candidate.provider.id
            or not _bounded_text(candidate.model.model_id, 255)
            or not candidate.model.capabilities.chat
            or not candidate.model.capabilities.streaming
            or not candidate.model.capabilities.token_usage
            or (tools and not candidate.model.capabilities.tools)
            or type(candidate.model.max_output_tokens) is not int
            or candidate.model.max_output_tokens <= 0
            or source.scheme != "https"
            or not source.hostname
            or source.username is not None
            or source.password is not None
            or source.query
            or source.fragment
            or not endpoint.base_url.endswith("/")
            or endpoint.chat_path != "messages"
            or not math.isfinite(read_timeout)
            or read_timeout <= 0
        ):
            raise ClaudeMessagesRejected("Invalid Claude Messages execution scope")
        self._candidate = deepcopy(candidate)
        self._billing = billing
        self._execution_id = execution_id
        self._check_live = check_live
        self._cancel_event = cancel_event
        self._read_timeout = read_timeout
        self._tools = deepcopy(tools)
        self._validators: dict[str, Draft202012Validator] = {}
        for tool in self._tools:
            validator = self._admit_tool(tool)
            if tool.name in self._validators:
                raise ClaudeMessagesRejected("Duplicate Claude Messages tool")
            self._validators[tool.name] = validator
        self._next_leg = 0
        self._messages = []
        self._assistant_content = []
        self._calls: dict[str, _ToolCall] = {}
        self._seen_call_ids: set[str] = set()

    @property
    def tools(self) -> tuple[ClaudeToolSpec, ...]:
        return deepcopy(self._tools)

    @staticmethod
    def _admit_tool(tool: ClaudeToolSpec) -> Draft202012Validator:
        if not isinstance(tool, ClaudeToolSpec):
            raise ClaudeMessagesRejected(
                "Claude Messages tool definition is outside its admitted scope"
            )
        schema = tool.input_schema
        if (
            not _bounded_text(tool.name, 64)
            or not _TOOL_NAME.fullmatch(tool.name)
            or not _bounded_text(tool.description, 1024)
            or not isinstance(schema, dict)
            or schema.get("type") != "object"
            or schema.get("additionalProperties") is not False
        ):
            raise ClaudeMessagesRejected(
                "Claude Messages tool definition is outside its admitted scope"
            )
        try:
            if len(json.dumps(schema, allow_nan=False)) > 4096:
                raise ValueError
            Draft202012Validator.check_schema(schema)
        except Exception:
            raise ClaudeMessagesRejected(
                "Claude Messages tool schema is invalid"
            ) from None
        return Draft202012Validator(schema, registry=Registry())

    async def initial(
        self,
        prompt: str,
        *,
        client: httpx.AsyncClient,
        emit: Emit,
        emit_progress: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        await self._require_live()
        if self._next_leg:
            raise ClaudeMessagesRejected("Claude Messages attempt was already used")
        if not _bounded_text(prompt, _EVENT_BYTES) or not prompt.strip():
            raise ClaudeMessagesRejected("Invalid Claude Messages prompt")
        await self._relay(
            [{"role": "user", "content": [{"type": "text", "text": prompt}]}],
            client,
            emit,
            emit_progress,
        )

    async def forward_native_request(
        self,
        payload: dict,
        *,
        prompt: str,
        client: httpx.AsyncClient,
        emit: Emit,
        emit_progress: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        """Accept one request from the native client and rebuild its history."""
        if (
            not isinstance(payload, dict)
            or payload.get("model") != self._candidate.model.model_id
            or payload.get("stream") is not True
            or payload.get("mcp_servers") not in (None, [])
            or not isinstance(messages := payload.get("messages"), list)
            or not messages
        ):
            raise ClaudeMessagesRejected("Claude Messages native request is outside its scope")
        declarations = payload.get("tools")
        if declarations is None:
            declarations = []
        if (
            not isinstance(declarations, list)
            or len(declarations) != len(self._validators)
            or any(
                not isinstance(tool, dict) or not isinstance(tool.get("name"), str)
                for tool in declarations
            )
            or {tool["name"] for tool in declarations} != self._validators.keys()
        ):
            raise ClaudeMessagesRejected("Claude Messages native tools are outside their scope")
        if not self._next_leg:
            if not _initial_prompt_matches(messages, prompt):
                raise ClaudeMessagesRejected("Claude Messages native prompt does not match")
            await self.initial(
                prompt, client=client, emit=emit, emit_progress=emit_progress
            )
            return
        await self.continuation(
            self._native_results(messages[-1]),
            client=client,
            emit=emit,
            emit_progress=emit_progress,
        )

    @staticmethod
    def _native_results(message: object) -> list[ClaudeToolResult]:
        if (
            not isinstance(message, dict)
            or message.get("role") != "user"
            or not isinstance(content := message.get("content"), list)
        ):
            raise ClaudeMessagesRejected("Invalid Claude Messages native tool results")
        results = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                # Reminders are local decorations and never become upstream input.
                continue
            if (
                not isinstance(block, dict)
                or block.get("type") != "tool_result"
                or not isinstance(identifier := block.get("tool_use_id"), str)
                or type(is_error := block.get("is_error", False)) is not bool
            ):
                raise ClaudeMessagesRejected("Invalid Claude Messages native tool results")
            output = block.get("content")
            if isinstance(output, list) and len(output) == 1 and isinstance(output[0], dict):
                piece = output[0]
                if piece.get("type") == "text":
                    output = piece.get("text")
            if not _bounded_text(output, _TOOL_BYTES):
                raise ClaudeMessagesRejected("Invalid Claude Messages native tool results")
            results.append(ClaudeToolResult(identifier, output, is_error))
        return results

    def resolve_native_tool(self, name: str, arguments: dict) -> ClaudeToolInvocation:
        """Map an MCP call without a tool-use ID to exactly one metered effect."""
        calls = [
            call.invocation
            for call in self._calls.values()
            if call.invocation.name == name
            and _same_arguments(arguments, call.invocation.arguments)
        ]
        if len(calls) != 1:
            raise ClaudeMessagesRejected("Claude Messages MCP call is ambiguous or unknown")
        return deepcopy(calls[0])

    async def authorize_tool(
        self,
        invocation: ClaudeToolInvocation,
        decide: Callable[[ClaudeToolInvocation], Awaitable[bool]],
    ) -> bool:
        await self._require_live()
        call = self._require_call(invocation)
        if call.permission_requested:
            raise ClaudeMessagesRejected(
                "Claude Messages tool permission was already used"
            )
        call.permission_requested = True
        allowed = await UnifiedAIClient._await_with_cancel(
            decide(deepcopy(call.invocation)), self._cancel_event
        )
        await self._require_live()
        if type(allowed) is not bool:
            raise ClaudeMessagesRejected("Invalid Claude Messages tool permission")
        call.approved = allowed
        if not allowed:
            call.result = ClaudeToolResult(
                invocation.tool_use_id, CLAUDE_TOOL_DENIAL, is_error=True
            )
        return allowed

    async def execute_tool(
        self,
        invocation: ClaudeToolInvocation,
        execute: Callable[[ClaudeToolInvocation], Awaitable[ClaudeToolResult]],
    ) -> ClaudeToolResult:
        await self._require_live()
        call = self._require_call(invocation)
        if not call.approved or call.started:
            raise ClaudeMessagesRejected("Claude Messages tool was not authorized")
        call.started = True
        result = await UnifiedAIClient._await_with_cancel(
            execute(deepcopy(call.invocation)), self._cancel_event
        )
        await self._require_live()
        if (
            not isinstance(result, ClaudeToolResult)
            or result.tool_use_id != invocation.tool_use_id
            or type(result.is_error) is not bool
            or not _bounded_text(result.content, _TOOL_BYTES)
            or not result.content.strip()
        ):
            raise ClaudeMessagesRejected("Invalid Claude Messages tool result")
        call.result = result
        return result

    async def continuation(
        self,
        results: list[ClaudeToolResult],
        *,
        client: httpx.AsyncClient,
        emit: Emit,
        emit_progress: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        await self._require_live()
        provided = {}
        for result in results:
            if (
                not isinstance(result, ClaudeToolResult)
                or not isinstance(result.tool_use_id, str)
                or type(result.is_error) is not bool
                or result.tool_use_id in provided
            ):
                raise ClaudeMessagesRejected("Invalid Claude Messages continuation")
            provided[result.tool_use_id] = result
        if (
            not self._calls
            or provided.keys() != self._calls.keys()
            or any(call.result != provided[key] for key, call in self._calls.items())
        ):
            raise ClaudeMessagesRejected(
                "Claude Messages continuation does not match the authorized results"
            )
        outputs = [
            {
                "type": "tool_result",
                "tool_use_id": key,
                "content": provided[key].content,
                "is_error": provided[key].is_error,
            }
            for key in self._calls
        ]
        await self._relay(
            [
                *self._messages,
                {"role": "assistant", "content": self._assistant_content},
                {"role": "user", "content": outputs},
            ],
            client,
            emit,
            emit_progress,
        )

    def _require_call(self, invocation: ClaudeToolInvocation) -> _ToolCall:
        call = (
            self._calls.get(invocation.tool_use_id)
            if isinstance(invocation, ClaudeToolInvocation)
            and isinstance(invocation.tool_use_id, str)
            else None
        )
        if (
            call is None
            or invocation.name != call.invocation.name
            or not _same_arguments(invocation.arguments, call.invocation.arguments)
        ):
            raise ClaudeMessagesRejected(
                "Claude Messages tool call does not match provider evidence"
            )
        return call

    async def _require_live(self):
        if get_billing_context() != self._billing:
            raise ClaudeMessagesRejected("Claude Messages billing scope does not match")
        if (
            self._cancel_event.is_set()
            or await self._check_live() is not True
            or self._cancel_event.is_set()
        ):
            raise ReviewCancelledError("Claude Messages execution ownership was lost")

    async def _relay(self, messages, client, emit, emit_progress):
        candidate = self._candidate
        endpoint = candidate.endpoint
        adapter = AnthropicNativeAdapter()
        headers = adapter.build_headers(candidate.credential, endpoint)
        headers |= {"Accept": "text/event-stream", "Accept-Encoding": "identity"}
        body = {
            "model": candidate.model.model_id,
            "messages": messages,
            "stream": True,
            "max_tokens": candidate.model.max_output_tokens,
            "thinking": {"type": "disabled"},
        }
        if self._tools:
            body["tools"] = [
                {
                    "name": tool.name,
                    "description": tool.description,
                    "input_schema": tool.input_schema,
                }
                for tool in self._tools
            ]
            body["tool_choice"] = {"type": "auto"}
        if len(json.dumps(body, ensure_ascii=True, allow_nan=False)) > _REQUEST_BYTES:
            raise ClaudeMessagesRejected("Claude Messages request exceeds its limit")
        leg = self._next_leg
        self._next_leg += 1
        self._messages = messages
        self._calls = {}
        self._assistant_content = []
        call_id = str(
            uuid5(
                NAMESPACE_URL,
                f"sakura:claude-messages:{self._billing.operation_id}:{self._execution_id}:{leg}",
            )
        )
        observed = _Message(candidate.model.model_id, self._validators)

        async def observe():
            async with ProviderUsageMeter(
                call_id=call_id,
                account_id=candidate.account_id,
                provider_id=candidate.provider.id,
                model_id=candidate.model.model_id,
                protocol_family=ProtocolFamily.ANTHROPIC_NATIVE.value,
                call_kind="chat_stream",
                role="agent_team" if self._billing.feature == "agent" else "main",
                logical_call_id=call_id,
            ) as meter:
                meter.usage_complete = False
                await self._require_live()
                async with client.stream(
                    "POST",
                    adapter.resolve_messages_url(endpoint),
                    headers=headers,
                    json=body,
                    timeout=adapter.transport_timeout(self._read_timeout),
                    follow_redirects=False,
                ) as response:
                    if not response.is_success:
                        raise ClaudeMessagesRejected(
                            f"Claude Messages upstream returned HTTP {response.status_code}"
                        )
                    if response.headers.get("content-type", "").partition(";")[
                        0
                    ].strip().lower() != "text/event-stream" or response.headers.get(
                        "content-encoding", ""
                    ).strip().lower() not in {"", "identity"}:
                        raise ClaudeMessagesRejected(
                            "Claude Messages upstream did not return plain SSE"
                        )
                    async with aclosing(_frames(response.aiter_raw())) as frames:
                        while True:
                            try:
                                async with asyncio.timeout(self._read_timeout):
                                    event = await anext(frames)
                            except StopAsyncIteration:
                                raise ClaudeMessagesRejected(
                                    "Claude Messages stream ended before its terminal event"
                                ) from None
                            await self._require_live()
                            if event is None:
                                if emit_progress is not None:
                                    await emit_progress()
                                continue
                            complete = observed.observe(event)
                            if observed.usage:
                                meter.usage = usage_from_mapping(observed.usage)
                            if complete:
                                meter.usage_complete = (
                                    observed.usage_valid
                                    and observed.final_output
                                    and len(observed.usage) == len(_USAGE_KEYS)
                                )
                                break
                            if observed.release(event):
                                await emit(event)
            await self._require_live()
            if observed.calls:
                if not meter.usage_complete:
                    raise ClaudeMessagesRejected(
                        "Claude Messages tool requires complete usage for its provider call"
                    )
                if self._seen_call_ids.intersection(observed.calls):
                    raise ClaudeMessagesRejected("Claude Messages tool call was already used")
                self._seen_call_ids.update(observed.calls)
                self._calls = {
                    key: _ToolCall(invocation)
                    for key, invocation in observed.calls.items()
                }
                self._assistant_content = observed.assistant_content
            try:
                for frame in [*observed.held_frames, event]:
                    await self._require_live()
                    await emit(frame)
            except BaseException:
                self._calls = {}
                raise

        with sensitive_log_scope(
            candidate.credential, *endpoint.extra_headers.values()
        ):
            await UnifiedAIClient._await_with_cancel(observe(), self._cancel_event)
