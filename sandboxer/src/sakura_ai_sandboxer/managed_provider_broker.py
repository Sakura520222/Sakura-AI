"""Single-call handoff between sandboxd's provider socket and the trusted App."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import AsyncGenerator, Callable
from contextlib import aclosing
from typing import Literal
from uuid import UUID

from pydantic import Field, StrictFloat, StrictInt, StrictStr, model_validator

from .claude_enrollment import (
    CLAUDE_BACKEND,
    CLAUDE_SESSION_PATTERN,
    claude_provider_call_id,
)
from .codex_approvals import CodexApprovalMode
from .codex_enrollment import codex_chat_provider_call_id, codex_provider_call_id
from .codex_tool_policy import (
    CHAT_EVIDENCE_TOOL,
    CodexChatScope,
    CodexReadToolSpec,
    CodexToolExchange,
    ToolWireRejected,
    canonical,
)
from .codex_workspace_wire import (
    MANAGED_WORKSPACE_TOOLS,
    WORKSPACE_TOOLS,
    codex_workspace_call_id,
    project_workspace_request,
    validate_workspace_tool_call,
    workspace_model_catalog,
)
from .errors import (
    InvalidRequestError,
    PolicyDeniedError,
    RequestConflictError,
    RuntimeUnavailableError,
)
from .managed_protocol import (
    BACKEND,
    CLAUDE_MESSAGE_EVENT_TYPES,
    OPENCODE_BACKEND,
    ManagedBackendStart,
)
from .models import StrictModel
from .opencode_profile import (
    OPENCODE_RELAY_MODEL,
    OPENCODE_RELAY_PORT,
    OpenCodeProviderRelay,
    text_profile,
)
from .opencode_profile import (
    chat_provider_call_id as opencode_chat_provider_call_id,
)
from .opencode_profile import (
    provider_call_id as opencode_provider_call_id,
)
from .provider_socket import (
    PROVIDER_READ_PROGRESS_FRAME,
    ProviderSocketBinding,
    project_tool_request,
    validate_provider_request,
)

MAX_FRAME_BYTES = 256 * 1024
_TEXT_EVENTS = frozenset(
    {
        "response.created",
        "response.in_progress",
        "response.completed",
        "response.output_item.added",
        "response.output_item.done",
        "response.content_part.added",
        "response.content_part.done",
        "response.output_text.delta",
        "response.output_text.done",
        "response.refusal.delta",
        "response.refusal.done",
        "response.reasoning_summary_part.added",
        "response.reasoning_summary_part.done",
        "response.reasoning_summary_text.delta",
        "response.reasoning_summary_text.done",
        "response.reasoning_text.delta",
        "response.reasoning_text.done",
    }
)
_TOOL_ARGUMENT_EVENTS = frozenset(
    {"response.function_call_arguments.delta", "response.function_call_arguments.done"}
)
_WORKSPACE_ARGUMENT_EVENTS = _TOOL_ARGUMENT_EVENTS | {
    "response.custom_tool_call_input.delta",
    "response.custom_tool_call_input.done",
}


def _text_part(part: object) -> bool:
    if not isinstance(part, dict):
        return False
    if part.get("type") == "output_text":
        return (
            not set(part) - {"type", "text", "annotations", "logprobs"}
            and isinstance(part.get("text"), str)
            and part.get("annotations", []) == []
            and part.get("logprobs", []) == []
        )
    return (
        part.get("type") == "refusal"
        and set(part) == {"type", "refusal"}
        and isinstance(part["refusal"], str)
    )


def _reasoning_text(parts: object, *, kind: str) -> bool:
    return isinstance(parts, list) and all(
        isinstance(part, dict)
        and set(part) == {"type", "text"}
        and part["type"] == kind
        and isinstance(part["text"], str)
        for part in parts
    )


def _text_output_item(item: object, *, allow_encrypted: bool = False) -> bool:
    if not isinstance(item, dict):
        return False
    if item.get("type") == "message":
        content = item.get("content")
        return (
            not set(item) - {"type", "id", "role", "status", "content", "phase"}
            and item.get("role") == "assistant"
            and isinstance(content, list)
            and all(map(_text_part, content))
        )
    return (
        item.get("type") == "reasoning"
        and not set(item)
        - {"type", "id", "status", "summary", "content", "encrypted_content"}
        and (
            item.get("encrypted_content") is None
            or (allow_encrypted and isinstance(item["encrypted_content"], str))
        )
        and _reasoning_text(item.get("summary", []), kind="summary_text")
        and (
            item.get("content") is None
            or _reasoning_text(item["content"], kind="reasoning_text")
        )
    )


class OpenCodeModelLimits(StrictModel):
    context_tokens: StrictInt = Field(gt=0)
    output_tokens: StrictInt = Field(gt=0)

    @model_validator(mode="after")
    def validate_context(self):
        if self.output_tokens > self.context_tokens:
            raise ValueError("OpenCode output limit exceeds model context")
        return self

    def provider_profile(self) -> bytes:
        relay = OpenCodeProviderRelay(
            OPENCODE_RELAY_PORT, self.context_tokens, self.output_tokens
        )
        return json.dumps(text_profile(OPENCODE_RELAY_MODEL, relay)).encode()


class RegisteredProviderStart(ManagedBackendStart):
    task_id: StrictInt | None = Field(default=None, gt=0)
    execution_round: StrictInt | None = Field(default=None, ge=0)
    lease_fingerprint: StrictStr = Field(pattern=r"^[a-f0-9]{64}$")
    image_digest: StrictStr = Field(min_length=71, max_length=326)
    model_id: StrictStr = Field(min_length=1, max_length=255)
    read_idle_seconds: StrictFloat = Field(gt=0.0, allow_inf_nan=False)
    read_tool: CodexReadToolSpec | None = None
    chat: CodexChatScope | None = None
    opencode_limits: OpenCodeModelLimits | None = None
    workspace_mode: CodexApprovalMode | None = None
    workspace_context_window: StrictInt | None = Field(default=None, gt=0, le=2**53 - 1)
    claude_session_id: StrictStr | None = Field(default=None, pattern=CLAUDE_SESSION_PATTERN)

    @model_validator(mode="after")
    def one_execution_carrier(self):
        task = self.task_id is not None and self.execution_round is not None
        chat = (
            self.chat is not None
            and self.task_id is None
            and self.execution_round is None
        )
        if self.backend == CLAUDE_BACKEND:
            valid = (
                ((task and self.chat is None) or chat)
                and self.claude_session_id is not None
                and self.workspace_mode is None
                and self.read_tool is None
                and self.opencode_limits is None
            )
        elif self.claude_session_id is not None:
            valid = False
        elif self.workspace_mode is not None:
            valid = (
                task
                and self.backend == BACKEND
                and self.chat is None
                and self.read_tool is None
                and self.opencode_limits is None
            )
        elif self.backend == OPENCODE_BACKEND:
            valid = (
                ((task and self.chat is None) or chat)
                and self.read_tool is None
                and self.opencode_limits is not None
            )
        elif self.backend != BACKEND or self.opencode_limits is not None:
            valid = False
        elif self.chat is not None:
            valid = (
                chat
                and self.read_tool is not None
                and self.read_tool.name == CHAT_EVIDENCE_TOOL
            )
        else:
            valid = task
        if not valid or (
            self.workspace_context_window is not None and self.workspace_mode is None
        ):
            raise ValueError(
                "managed provider requires one authorized execution carrier"
            )
        return self

    def provider_call_id(self, *, continuation: bool = False) -> str:
        if self.backend == CLAUDE_BACKEND:
            subject = (
                f"chat:{self.chat.conversation_id}:{self.chat.turn_id}"
                if self.chat is not None
                else f"task:{self.task_id}:{self.execution_round}"
            )
            return claude_provider_call_id(subject, self.request_id)
        if self.chat is not None:
            if self.backend == OPENCODE_BACKEND:
                return opencode_chat_provider_call_id(
                    self.chat.conversation_id, self.chat.turn_id, self.request_id
                )
            return codex_chat_provider_call_id(
                self.chat.conversation_id,
                self.chat.turn_id,
                self.request_id,
                continuation=continuation,
            )
        assert self.task_id is not None and self.execution_round is not None
        if self.backend == OPENCODE_BACKEND:
            return opencode_provider_call_id(
                self.task_id, self.execution_round, self.request_id
            )
        return codex_provider_call_id(
            self.task_id,
            self.execution_round,
            self.request_id,
            continuation=continuation,
        )


class ProviderFrame(StrictModel):
    call_id: StrictStr = Field(pattern=r"^[a-f0-9]{32}$")
    sequence: StrictInt = Field(ge=0, le=2**31)
    kind: Literal["event", "progress", "completed"]
    event: dict | None = None

    @model_validator(mode="after")
    def validate_payload(self):
        if (self.event is not None) != (self.kind == "event"):
            raise ValueError("invalid provider frame")
        return self


class _ProviderCall:
    """Retain one request and at most the next output frame for a metered call."""

    def __init__(
        self,
        registration: RegisteredProviderStart,
        *,
        maximum_request_bytes: int,
        on_progress: Callable[[], None],
        continuation: bool = False,
        workspace_mode: CodexApprovalMode | None = None,
        workspace_tools: frozenset[str] = frozenset(),
        ordinal: int = 0,
    ) -> None:
        self.registration = registration
        self._workspace_mode = workspace_mode
        self._workspace_tools = workspace_tools
        self.ordinal = ordinal
        self._declarations: list[dict] = []
        self._declared_names: frozenset[str] = frozenset()
        assert workspace_mode is None or (
            registration.task_id is not None
            and registration.execution_round is not None
        )
        self.call_id = (
            codex_workspace_call_id(
                registration.task_id,
                registration.execution_round,
                registration.request_id,
                ordinal,
            )
            if workspace_mode is not None
            else registration.provider_call_id(continuation=continuation)
        )
        self._maximum_request_bytes = maximum_request_bytes
        self._progress = on_progress
        self._wake = asyncio.Event()
        self._request: dict | None = None
        self._used = False
        self._revoked = False
        self._finished = False
        self._pending: ProviderFrame | None = None
        self._encoded: bytes | None = None
        self._next_sequence = 0
        self._last_digest: bytes | None = None
        self._completed_event = False
        self._response_id: str | None = None
        self._opencode_usage = False
        self.exchange: CodexToolExchange | None = None

    @property
    def finished(self) -> bool:
        return self._finished

    @property
    def disconnected(self) -> bool:
        return self._revoked and not self._finished

    def revoke(self) -> None:
        self._revoked = True
        self._request = None
        self._pending = None
        self._encoded = None
        self._wake.set()

    def state(self) -> str:
        if self._revoked:
            raise RequestConflictError("managed provider stream is revoked")
        if self._finished:
            return "finished"
        return "pending" if self._request is None else "ready"

    def request(self) -> dict:
        state = self.state()
        if state != "ready":
            return {"state": state}
        # HTTP disconnects may lose the poll response. Read the same call
        # identity on retry; the App billing ledger decides whether to send.
        return {
            "state": "ready",
            "call_id": self.call_id,
            "payload": self._request,
            "next_sequence": self._next_sequence,
            **({"ordinal": self.ordinal} if self._workspace_mode is not None else {}),
        }

    def publish(self, frame: ProviderFrame) -> dict:
        if self._revoked or frame.call_id != self.call_id:
            raise RequestConflictError("managed provider call does not match")
        try:
            raw = json.dumps(
                frame.event, ensure_ascii=True, allow_nan=False, separators=(",", ":")
            ).encode()
        except ValueError, RecursionError:
            raise InvalidRequestError("managed provider event is invalid") from None
        data = b"data: " + raw + b"\n\n"
        backend = self.registration.backend
        if backend == CLAUDE_BACKEND and frame.kind == "event":
            assert frame.event is not None
            kind = frame.event.get("type")
            if not isinstance(kind, str) or kind not in CLAUDE_MESSAGE_EVENT_TYPES:
                raise InvalidRequestError("managed Claude Messages event is invalid")
            data = b"event: " + kind.encode("ascii") + b"\n" + data
        if len(data) > MAX_FRAME_BYTES:
            raise InvalidRequestError("managed provider event exceeds its limit")
        digest = hashlib.sha256(frame.kind.encode() + b"\x00" + raw).digest()
        if frame.sequence == self._next_sequence - 1 and digest == self._last_digest:
            return {"state": "accepted", "sequence": frame.sequence}
        if (
            self._request is None
            or self._finished
            or frame.sequence != self._next_sequence
        ):
            raise RequestConflictError("managed provider sequence does not match")
        completing = (
            backend in {BACKEND, CLAUDE_BACKEND}
            and frame.kind == "completed"
            and self._completed_event
            and self._pending is not None
            and self._pending.kind == "event"
        )
        if self._pending is not None and not completing:
            return {"state": "pending", "sequence": frame.sequence}

        if frame.kind == "event":
            assert frame.event is not None
            try:
                if backend == OPENCODE_BACKEND:
                    self._accept_opencode_event(frame.event)
                elif backend == CLAUDE_BACKEND:
                    if self._completed_event:
                        raise InvalidRequestError("managed Claude Messages stream already stopped")
                    self._completed_event = frame.event["type"] == "message_stop"
                else:
                    self._accept_event(frame.event)
            except ToolWireRejected as error:
                raise InvalidRequestError(str(error)) from None
        elif frame.kind == "completed" and not self._completed_event:
            raise RequestConflictError("managed provider completion was not observed")

        self._pending = frame
        if not completing:
            self._encoded = (
                b"data: [DONE]\n\n"
                if frame.kind == "completed"
                and backend == OPENCODE_BACKEND
                else data
            )
        self._next_sequence += 1
        self._last_digest = digest
        self._progress()
        self._wake.set()
        return {"state": "accepted", "sequence": frame.sequence}

    def _accept_opencode_event(self, event: dict) -> None:
        identity = event.get("id")
        try:
            valid_id = isinstance(identity, str) and str(UUID(identity)) == identity
        except ValueError:
            valid_id = False
        fields = {"id", "object", "created", "model", "choices"}
        choices = event.get("choices")
        if (
            not valid_id
            or self._response_id is not None
            and self._response_id != identity
            or event.get("object") != "chat.completion.chunk"
            or type(event.get("created")) is not int
            or event["created"] != 0
            or event.get("model") != OPENCODE_RELAY_MODEL.split("/", 1)[1]
            or not isinstance(choices, list)
        ):
            raise InvalidRequestError("managed OpenCode stream identity is invalid")
        if choices == []:
            usage = event.get("usage")
            if (
                not self._completed_event
                or self._opencode_usage
                or event.keys() != fields | {"usage"}
                or not isinstance(usage, dict)
                or usage.keys()
                != {"prompt_tokens", "completion_tokens", "total_tokens"}
                or any(type(value) is not int or value < 0 for value in usage.values())
                or usage["prompt_tokens"] + usage["completion_tokens"]
                != usage["total_tokens"]
            ):
                raise InvalidRequestError("managed OpenCode usage is invalid")
            self._opencode_usage = True
            return
        if (
            self._completed_event
            or event.keys() != fields
            or len(choices) != 1
            or not isinstance(choice := choices[0], dict)
            or choice.keys() != {"index", "delta", "finish_reason"}
            or type(choice["index"]) is not int
            or choice["index"] != 0
        ):
            raise InvalidRequestError("managed OpenCode output is invalid")
        delta, reason = choice["delta"], choice["finish_reason"]
        if reason is None:
            if (
                not isinstance(delta, dict)
                or delta.keys() != {"role", "content"}
                or delta["role"] != "assistant"
                or not isinstance(delta["content"], str)
                or not delta["content"]
            ):
                raise InvalidRequestError("managed OpenCode text is invalid")
        elif reason in ("stop", "length", "content_filter") and delta == {}:
            self._completed_event = True
        else:
            raise InvalidRequestError("managed OpenCode terminal frame is invalid")
        self._response_id = identity

    def _accept_event(self, event: dict) -> None:
        kind = event.get("type")
        if (
            self._completed_event
            or not isinstance(kind, str)
            or kind not in _TEXT_EVENTS
            and (self.exchange is None or kind not in _TOOL_ARGUMENT_EVENTS)
            and (self._workspace_mode is None or kind not in _WORKSPACE_ARGUMENT_EVENTS)
        ):
            raise InvalidRequestError("managed provider event is not admitted")
        if kind != "response.created" and self._response_id is None:
            raise InvalidRequestError("managed provider start was not observed")
        if kind in {"response.output_item.added", "response.output_item.done"}:
            item = event.get("item")
            if (
                self.exchange is not None
                and isinstance(item, dict)
                and item.get("type") == "function_call"
            ):
                self.exchange.check_provider_item(item, complete=kind.endswith(".done"))
            elif (
                self._workspace_mode is not None
                and isinstance(item, dict)
                and item.get("type") in ("function_call", "custom_tool_call")
            ):
                validate_workspace_tool_call(
                    item, self._declared_names, complete=kind.endswith(".done")
                )
            elif not _text_output_item(
                item, allow_encrypted=self._workspace_mode is not None
            ):
                raise InvalidRequestError(
                    "managed provider tool output is not admitted"
                )
        if kind in _TOOL_ARGUMENT_EVENTS and self.exchange is not None:
            self.exchange.check_provider_arguments(event)
        if kind in {"response.content_part.added", "response.content_part.done"}:
            part = event.get("part")
            if not _text_part(part):
                raise InvalidRequestError("managed provider content is not admitted")
        if kind in {"response.created", "response.completed"}:
            response = event.get("response")
            if (
                not isinstance(response, dict)
                or response.get("model") != self.registration.model_id
            ):
                raise InvalidRequestError("managed provider event model does not match")
            identity, output = response.get("id"), response.get("output", [])
            tools = response.get("tools", [])
            tool_output = self.exchange.call if self.exchange is not None else None
            declarations = (
                self._declarations
                if self._workspace_mode is not None
                else [self.exchange.tool.provider()]
                if self.exchange is not None
                else []
            )
            if (
                not isinstance(identity, str)
                or not identity
                or len(identity) > 255
                or (tools != [] and canonical(tools) != canonical(declarations))
                or not isinstance(output, list)
                or "attachments" in response
            ):
                raise InvalidRequestError("managed provider response is not admitted")
            for item in output:
                if _text_output_item(
                    item, allow_encrypted=self._workspace_mode is not None
                ):
                    continue
                if self._workspace_mode is not None and kind == "response.completed":
                    validate_workspace_tool_call(
                        item, self._declared_names, complete=True
                    )
                elif tool_output is None or item != tool_output:
                    raise InvalidRequestError(
                        "managed provider response contains an unapproved item"
                    )
            if kind == "response.created" and self._response_id is None:
                if (
                    self.exchange is not None or self._workspace_mode is not None
                ) and output:
                    raise InvalidRequestError("first provider event already has output")
                self._response_id = identity
                return
            if (
                kind == "response.completed"
                and identity == self._response_id
                and response.get("status") == "completed"
            ):
                if self.exchange is not None:
                    self.exchange.record_completed_output(output)
                self._completed_event = True
                return
            raise InvalidRequestError(
                "managed provider response identity does not match"
            )

    async def open_stream(
        self,
        request: dict,
        *,
        projected_tool: bool = False,
        exchange: CodexToolExchange | None = None,
    ) -> AsyncGenerator[bytes]:
        if self._revoked or (self._used and not projected_tool):
            raise RuntimeUnavailableError(
                "managed provider request is no longer available"
            )
        if self._used:
            raise RequestConflictError("managed provider request is already used")
        if self._workspace_mode is not None:
            projected = project_workspace_request(
                request,
                self.registration.model_id,
                self._workspace_mode,
                self._workspace_tools,
            )
            self._declarations = projected["tools"]
            self._declared_names = frozenset(
                tool["name"] for tool in self._declarations
            )
        elif not projected_tool and self.registration.backend == BACKEND:
            validate_provider_request(request, self.registration.model_id)
        elif self.registration.backend == CLAUDE_BACKEND and (
            request.get("model") != self.registration.model_id
            or request.get("stream") is not True
            or request.get("tools") not in (None, [])
            or request.get("mcp_servers") not in (None, [])
        ):
            raise InvalidRequestError("managed Claude provider request is outside text scope")
        if (
            len(json.dumps(request, ensure_ascii=True).encode())
            > self._maximum_request_bytes
        ):
            raise InvalidRequestError(
                "managed provider request exceeds its control limit"
            )
        self._used = True
        self.exchange = exchange
        self._request = request.copy()
        self._progress()
        try:
            while not self._revoked:
                if self._pending is None or (
                    self.registration.backend in {BACKEND, CLAUDE_BACKEND}
                    and self._completed_event
                    and self._pending.kind == "event"
                ):
                    # Native Codex may close HTTP immediately on the last
                    # event. Hold it until the App seals the metered stream.
                    self._wake.clear()
                    await self._wake.wait()
                    continue
                frame, encoded = self._pending, self._encoded
                self._pending = None
                self._encoded = None
                assert encoded is not None
                if frame.kind == "completed":
                    self._finished = True
                    yield encoded
                    return
                yield (
                    PROVIDER_READ_PROGRESS_FRAME
                    if frame.kind == "progress"
                    else encoded
                )
            raise RuntimeUnavailableError("managed provider stream was revoked")
        finally:
            self._request = None
            if not self._finished:
                self.revoke()


class ProviderBroker:
    """Admit the ordered provider requests of one registered native session."""

    def __init__(
        self,
        registration: RegisteredProviderStart,
        *,
        maximum_request_bytes: int,
        on_progress: Callable[[], None],
        workspace_mode: CodexApprovalMode | None = None,
        workspace_tools: frozenset[str] = frozenset(),
        isolated_executor: bool = False,
    ) -> None:
        self.registration = registration
        if registration.workspace_mode is not None:
            workspace_mode = registration.workspace_mode
            workspace_tools = (
                WORKSPACE_TOOLS if isolated_executor else MANAGED_WORKSPACE_TOOLS
            )
        if workspace_mode is not None and (
            not isinstance(workspace_mode, CodexApprovalMode)
            or registration.backend != BACKEND
            or registration.chat is not None
            or registration.read_tool is not None
            or not workspace_tools
            or not workspace_tools <= WORKSPACE_TOOLS
        ):
            raise InvalidRequestError("workspace provider scope is invalid")
        self._workspace_mode = workspace_mode
        self._isolated_executor = isolated_executor
        self._workspace_tools = workspace_tools
        self._maximum_request_bytes = maximum_request_bytes
        self._on_progress = on_progress
        self._first = _ProviderCall(
            registration,
            maximum_request_bytes=maximum_request_bytes,
            on_progress=on_progress,
            workspace_mode=workspace_mode,
            workspace_tools=workspace_tools,
        )
        self._second = (
            _ProviderCall(
                registration,
                maximum_request_bytes=maximum_request_bytes,
                on_progress=on_progress,
                continuation=True,
            )
            if registration.read_tool is not None
            else None
        )
        self._workspace_current = self._first
        self._workspace_previous: _ProviderCall | None = None
        self._workspace_steer: tuple[int, int] | None = None
        self._workspace_interruptions: dict[int, dict] = {}
        self._workspace_interrupted_calls: dict[str, dict] = {}
        self._revoked = False

    @property
    def call_id(self) -> str:
        return self._first.call_id

    def binding(self, runtime_id: str) -> ProviderSocketBinding:
        limits = self.registration.opencode_limits
        workspace_catalog = None
        if self.registration.workspace_mode is not None:
            workspace_catalog = workspace_model_catalog(
                self.registration.model_id,
                self.registration.workspace_context_window,
                isolated_executor=self._isolated_executor,
            )
        return ProviderSocketBinding(
            runtime_id,
            self.registration.model_id,
            self.open_stream,
            self.registration.read_idle_seconds,
            read_tool=self._second is not None,
            opencode_profile=limits.provider_profile() if limits is not None else None,
            workspace_mode=self._workspace_mode,
            isolated_executor=self._isolated_executor,
            codex_workspace_catalog=workspace_catalog,
            claude_profile=(
                json.dumps({
                    "model": self.registration.model_id,
                    "session_id": self.registration.claude_session_id,
                }, ensure_ascii=True).encode()
                if self.registration.claude_session_id is not None
                else None
            ),
        )

    def revoke(self) -> None:
        self._revoked = True
        self._first.revoke()
        if self._second is not None:
            self._second.revoke()
        if self._workspace_mode is not None:
            self._workspace_current.revoke()
            if self._workspace_previous is not None:
                self._workspace_previous.revoke()

    def _current(self) -> _ProviderCall:
        if self._revoked:
            raise RequestConflictError("managed provider stream is revoked")
        if self._workspace_mode is not None:
            return self._workspace_current
        exchange = self._first.exchange
        if (
            self._second is not None
            and self._first.finished
            and exchange is not None
            and exchange.call is not None
        ):
            return self._second
        return self._first

    def state(self) -> str:
        return self._current().state()

    def expect_workspace_steering(self, request_id: int) -> None:
        current = self._current()
        if self._workspace_mode is not None and not current.finished:
            self._observe_workspace_disconnect(current)
            self._workspace_steer = (current.ordinal, request_id)

    def _observe_workspace_disconnect(self, current: _ProviderCall) -> None:
        expected = self._workspace_steer
        if (
            current.disconnected
            and expected is not None
            and expected[0] == current.ordinal
        ):
            self._workspace_steer = None
            if current.ordinal not in self._workspace_interruptions:
                marker = {
                    "state": "superseded",
                    "ordinal": current.ordinal,
                    "call_id": current.call_id,
                    "steer_id": expected[1],
                }
                self._workspace_interruptions[current.ordinal] = marker
                self._workspace_interrupted_calls[current.call_id] = marker

    def request(self, ordinal: int | None = None) -> dict:
        current = self._current()
        if self._workspace_mode is None:
            return current.request()
        self._observe_workspace_disconnect(current)
        selected = current.ordinal if ordinal is None else ordinal
        interrupted = self._workspace_interruptions.get(selected)
        if interrupted is not None:
            return interrupted
        if selected == current.ordinal + 1 and (
            not current.disconnected or current.ordinal in self._workspace_interruptions
        ):
            return {"state": "pending"}
        if selected != current.ordinal:
            raise RequestConflictError("managed workspace ordinal does not match")
        return current.request()

    def status(self, ordinal: int | None = None) -> dict:
        if self._workspace_mode is None:
            return {"state": self.state()}
        data = self.request(ordinal)
        return {
            key: value
            for key, value in data.items()
            if key not in ("payload", "next_sequence")
        }

    def publish(self, frame: ProviderFrame) -> dict:
        current = self._current()
        if self._workspace_mode is not None:
            self._observe_workspace_disconnect(current)
            if interrupted := self._workspace_interrupted_calls.get(frame.call_id):
                return {**interrupted, "sequence": frame.sequence}
            previous = self._workspace_previous
            if previous is not None and frame.call_id == previous.call_id:
                return previous.publish(frame)
            return current.publish(frame)
        if current is not self._first and frame.call_id == self._first.call_id:
            # Still acknowledge an identical retry of the first terminal receipt.
            return self._first.publish(frame)
        return current.publish(frame)

    def observe_native_call(self, frame: dict) -> bool:
        exchange = self._first.exchange
        if self._revoked or exchange is None:
            raise PolicyDeniedError("native tool call has no active provider stream")
        if self._first.state() == "ready":
            # Codex can request the tool upon receiving output_item.done.
            return False
        try:
            exchange.observe_native_call(frame)
        except ToolWireRejected as error:
            raise PolicyDeniedError(str(error)) from None
        return True

    def admit_native_reply(self, frame: dict) -> None:
        exchange = self._first.exchange
        if self._revoked or not self._first.finished or exchange is None:
            raise PolicyDeniedError(
                "native tool reply arrived before metered completion"
            )
        try:
            exchange.admit_native_reply(frame)
        except ToolWireRejected, UnicodeError:
            raise PolicyDeniedError("native tool reply is not admitted") from None

    async def open_stream(self, request: dict) -> AsyncGenerator[bytes]:
        current = self._current()
        if self._workspace_mode is not None:
            self._observe_workspace_disconnect(current)
        if self._workspace_mode is not None and (
            current.finished or current.ordinal in self._workspace_interruptions
        ):
            self._workspace_previous = current if current.finished else None
            current = _ProviderCall(
                self.registration,
                maximum_request_bytes=self._maximum_request_bytes,
                on_progress=self._on_progress,
                workspace_mode=self._workspace_mode,
                workspace_tools=self._workspace_tools,
                ordinal=current.ordinal + 1,
            )
            self._workspace_current = current
        tool = self.registration.read_tool
        first_exchange = None
        if tool is not None:
            if current is self._first:
                if self._first.exchange is not None:
                    raise RequestConflictError(
                        "the first managed tool request was already used"
                    )
                projected = project_tool_request(
                    request, self.registration.model_id, tool
                )
                first_exchange = CodexToolExchange(tool, request)
            else:
                exchange = self._first.exchange
                assert exchange is not None
                continuation = exchange.validate_continuation(request)
                projected = project_tool_request(
                    request,
                    self.registration.model_id,
                    tool,
                    continuation=continuation,
                )
        else:
            projected = request
        async with aclosing(
            current.open_stream(
                projected, projected_tool=tool is not None, exchange=first_exchange
            )
        ) as frames:
            async for frame in frames:
                yield frame
