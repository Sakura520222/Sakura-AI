"""Meter each native workspace Responses request before releasing tool frames."""

from __future__ import annotations

import asyncio
import hashlib
import math
from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import dataclass, field

import httpx

from backend.core.ai_protocol.models import ResolvedModel, UnifiedUsage
from backend.core.config import get_settings
from backend.core.log_sanitizer import sensitive_log_scope
from backend.services.billing_context import BillingContext
from backend.services.codex_responses_meter import (
    CodexResponsesCall,
    CodexResponsesIdentity,
    CodexResponsesRejected,
    _provider_usage,
)
from backend.services.codex_responses_upstream import (
    _MAX_FRAME_BYTES,
    _MAX_REQUEST_BYTES,
    _TEXT_EVENT_TYPES,
    _text_output_item,
    _text_part,
    open_codex_responses,
    validate_codex_responses_endpoint,
)
from sandboxer.src.sakura_ai_sandboxer.codex_approvals import CodexApprovalMode
from sandboxer.src.sakura_ai_sandboxer.codex_tool_policy import (
    ToolWireRejected,
    canonical,
    tool_arguments,
)
from sandboxer.src.sakura_ai_sandboxer.codex_workspace_wire import (
    TOOL_INPUT,
    WORKSPACE_TOOLS,
    codex_workspace_call_id,
    project_workspace_request,
    validate_workspace_tool_call,
)

_TOOL_EVENTS = {
    "response.function_call_arguments.delta": ("function_call", False),
    "response.function_call_arguments.done": ("function_call", True),
    "response.custom_tool_call_input.delta": ("custom_tool_call", False),
    "response.custom_tool_call_input.done": ("custom_tool_call", True),
}
_RESPONSE_EVENTS = frozenset(
    {"response.created", "response.in_progress", "response.completed"}
)
_HELD_BYTES = 1024 * 1024
WorkspaceUsageHandler = Callable[[str, UnifiedUsage | None], Awaitable[None]]


def _patch_function(tool: dict) -> dict:
    return {
        "type": "function",
        "name": tool["name"],
        "description": tool["description"],
        "strict": True,
        "parameters": {
            "type": "object",
            "properties": {
                "patch": {
                    "type": "string",
                    "description": "Patch text from *** Begin Patch through *** End Patch.",
                }
            },
            "required": ["patch"],
            "additionalProperties": False,
        },
    }


def _provider_input(item: dict) -> dict:
    if item["type"] == "custom_tool_call":
        return {
            **{key: value for key, value in item.items() if key != "input"},
            "type": "function_call",
            "arguments": canonical({"patch": item["input"]}),
        }
    if item["type"] == "custom_tool_call_output":
        # The native custom output ID belongs to a different Responses item
        # type. The inline function result is paired by the verified call ID.
        return {
            "type": "function_call_output",
            "call_id": item["call_id"],
            "output": item["output"],
        }
    return item


def _is_patch_function(item: object) -> bool:
    return (
        isinstance(item, dict)
        and item.get("type") == "function_call"
        and item.get("name") == "apply_patch"
    )


def _patch_text(value: object) -> str:
    arguments = tool_arguments(value, limit=_MAX_FRAME_BYTES)
    if set(arguments) != {"patch"} or not isinstance(arguments["patch"], str):
        raise ToolWireRejected("Workspace patch function arguments are invalid")
    return arguments["patch"]


def _native_item(item: dict, *, complete: bool) -> dict:
    if not _is_patch_function(item):
        return item
    if item.keys() != {"type", "id", "call_id", "name", "status", "arguments"}:
        raise ToolWireRejected("Workspace patch function identity is invalid")
    if not complete and item["arguments"] != "":
        raise ToolWireRejected("Workspace patch started with unverified input")
    return {
        **{key: value for key, value in item.items() if key != "arguments"},
        "type": "custom_tool_call",
        "input": _patch_text(item["arguments"]) if complete else "",
    }


def _call_digest(item: dict) -> bytes:
    kind = item["type"]
    value = item[TOOL_INPUT[kind]]
    if kind == "function_call":
        value = tool_arguments(value)
    identity = [kind, item["id"], item["name"], item["call_id"], value]
    return hashlib.sha256(canonical(identity).encode()).digest()


@dataclass(slots=True)
class _ToolItem:
    started: dict = field(repr=False)
    fragments: list[str] = field(default_factory=list, repr=False)
    input_done: bool = False
    finished: dict | None = field(default=None, repr=False)


class _WorkspaceResponse:
    def __init__(self, tools: list[dict], previous_calls: dict[str, bytes]):
        self._native_tools = tools
        self._declarations = [
            _patch_function(tool) if tool["name"] == "apply_patch" else tool
            for tool in tools
        ]
        self._provider_tool_choice = (
            {
                "type": "allowed_tools",
                "mode": "auto",
                "tools": [
                    {"type": tool["type"], "name": tool["name"]}
                    for tool in self._declarations
                ],
            }
            if self._declarations
            else "none"
        )
        self._names = frozenset(tool["name"] for tool in tools)
        self._previous_calls = previous_calls
        self._items: dict[int, _ToolItem] = {}
        self._text_indexes: set[int] = set()
        self._held: list[dict] = []
        self._held_size = 0

    def provider_request(self, body: dict) -> dict:
        return {
            **body,
            "tools": self._declarations,
            "tool_choice": self._provider_tool_choice,
            "input": [_provider_input(item) for item in body["input"]],
        }

    def check(self, event: dict) -> None:
        kind = event.get("type")
        if (
            not isinstance(kind, str)
            or kind not in _TEXT_EVENT_TYPES | _TOOL_EVENTS.keys()
        ):
            raise CodexResponsesRejected("Workspace Responses event is not supported")
        if kind in _TOOL_EVENTS:
            self._check_tool_input(kind, event)
        elif kind in {"response.output_item.added", "response.output_item.done"}:
            self._check_item(kind.endswith(".done"), event)
        elif kind in {"response.content_part.added", "response.content_part.done"}:
            if not _text_part(event.get("part")):
                raise CodexResponsesRejected(
                    "Workspace response content is not supported"
                )
        elif kind in _RESPONSE_EVENTS:
            self._check_response(
                event.get("response"), complete=kind == "response.completed"
            )

    def _check_item(self, complete: bool, event: dict) -> None:
        index = event.get("output_index")
        if type(index) is not int or index < 0:
            raise CodexResponsesRejected("Workspace output index is invalid")
        item = event.get("item")
        if _text_output_item(item, allow_encrypted=True):
            if index in self._items:
                raise CodexResponsesRejected("Workspace tool index changed type")
            self._text_indexes.add(index)
            return
        try:
            if isinstance(item, dict) and item.get("type") == "custom_tool_call":
                raise ToolWireRejected(
                    "Workspace provider returned an undeclared tool format"
                )
            projected = _native_item(item, complete=complete)
            validate_workspace_tool_call(projected, self._names, complete=complete)
        except ToolWireRejected as exc:
            raise CodexResponsesRejected(str(exc)) from None
        if not complete:
            if (
                index in self._items
                or index in self._text_indexes
                or item["call_id"] in self._previous_calls
                or any(
                    pending.started["call_id"] == item["call_id"]
                    or pending.started["id"] == item["id"]
                    for pending in self._items.values()
                )
            ):
                raise CodexResponsesRejected("Workspace tool identity is repeated")
            self._items[index] = _ToolItem(item)
            return
        pending = self._items.get(index)
        if (
            pending is None
            or pending.finished is not None
            or any(
                pending.started[key] != item[key]
                for key in ("type", "id", "call_id", "name")
            )
        ):
            raise CodexResponsesRejected("Workspace tool completion does not match")
        value = item[TOOL_INPUT[item["type"]]]
        if pending.fragments and "".join(pending.fragments) != value:
            raise CodexResponsesRejected(
                "Workspace tool fragments do not match its completion"
            )
        pending.finished = item

    def _check_tool_input(self, kind: str, event: dict) -> None:
        expected, complete = _TOOL_EVENTS[kind]
        index = event.get("output_index")
        pending = self._items.get(index) if type(index) is int else None
        value = event.get(TOOL_INPUT[expected] if complete else "delta")
        if (
            pending is None
            or pending.started["type"] != expected
            or pending.started["id"] != event.get("item_id")
            or pending.finished is not None
            or pending.input_done
            or not isinstance(value, str)
            or (
                complete
                and event.get("name", pending.started["name"])
                != pending.started["name"]
            )
        ):
            raise CodexResponsesRejected("Workspace tool input does not match")
        if not complete:
            pending.fragments.append(value)
        else:
            if pending.fragments and "".join(pending.fragments) != value:
                raise CodexResponsesRejected(
                    "Workspace tool input changed during streaming"
                )
            if not pending.fragments:
                pending.fragments.append(value)
            pending.input_done = True

    def _matches_tool_declarations(self, tools: object, tool_choice: object) -> bool:
        if not isinstance(tools, list):
            return False
        if not tools or canonical(tools) == canonical(self._declarations):
            return True
        # A gateway may advertise its built-in image tool even when the echoed
        # selection explicitly excludes it. Only the native declarations are
        # forwarded, and streamed items still have to match an admitted tool.
        trailing = tools[-1]
        return (
            tool_choice == self._provider_tool_choice
            and len(tools) == len(self._declarations) + 1
            and isinstance(trailing, dict)
            and trailing.get("type") == "image_generation"
            and trailing.get("name") is None
            and "parameters" not in trailing
            and canonical(tools[:-1]) == canonical(self._declarations)
        )

    def _check_response(self, response: object, *, complete: bool) -> None:
        if not isinstance(response, dict):
            raise CodexResponsesRejected("Workspace Responses body is invalid")
        tools, output = response.get("tools", []), response.get("output", [])
        if (
            not self._matches_tool_declarations(tools, response.get("tool_choice"))
            or (
                "tool_choice" in response
                and response["tool_choice"] != self._provider_tool_choice
            )
            or not isinstance(output, list)
            or "attachments" in response
            or (not complete and output)
        ):
            raise CodexResponsesRejected(
                "Workspace Responses body is outside its tool scope"
            )
        if not complete:
            return
        seen = set()
        for index, item in enumerate(output):
            if _text_output_item(item, allow_encrypted=True):
                continue
            pending = self._items.get(index)
            if pending is None or pending.finished is None or item != pending.finished:
                raise CodexResponsesRejected("Workspace terminal effect does not match")
            seen.add(index)
        if seen != self._items.keys():
            raise CodexResponsesRejected("Workspace terminal omitted a tool result")

    async def emit(
        self, event: dict, publish: Callable[[dict], Awaitable[None]]
    ) -> None:
        if event["type"] == "response.completed":
            # CodexResponsesCall emits the terminal only after the SQL receipt.
            for frame in self._held:
                native = self._native_event(frame)
                if native is not None:
                    await publish(native)
            self._held.clear()
        elif self._items:
            self._held_size += len(canonical(event))
            if self._held_size > _HELD_BYTES:
                raise CodexResponsesRejected(
                    "Workspace tool stream exceeds its receipt buffer"
                )
            self._held.append(event)
            return
        native = self._native_event(event)
        if native is not None:
            await publish(native)

    def _native_event(self, event: dict) -> dict | None:
        kind = event["type"]
        if kind in {"response.output_item.added", "response.output_item.done"}:
            return {
                **event,
                "item": _native_item(event["item"], complete=kind.endswith(".done")),
            }
        if kind in _TOOL_EVENTS:
            pending = self._items[event["output_index"]]
            if _is_patch_function(pending.started):
                if kind.endswith(".delta"):
                    # The checked JSON fragments have no native counterpart until complete.
                    return None
                return {
                    **{
                        key: value for key, value in event.items() if key != "arguments"
                    },
                    "type": "response.custom_tool_call_input.done",
                    "input": _patch_text(event["arguments"]),
                    "name": "apply_patch",
                }
        if kind in _RESPONSE_EVENTS:
            response = event["response"].copy()
            if response.get("tools"):
                response["tools"] = self._native_tools
            if "tool_choice" in response:
                response["tool_choice"] = "auto"
            if response.get("output"):
                response["output"] = [
                    _native_item(item, complete=True) for item in response["output"]
                ]
            return {**event, "response": response}
        return event

    def remember_calls(self) -> None:
        for pending in self._items.values():
            assert pending.finished is not None
            item = _native_item(pending.finished, complete=True)
            self._previous_calls[item["call_id"]] = _call_digest(item)


class CodexWorkspaceResponsesRelay:
    """Use the same durable meter for the main model, reviewer, and continuation."""

    def __init__(
        self,
        *,
        task_id: int,
        execution_round: int,
        session_id: str,
        mode: CodexApprovalMode,
        allowed_tools: frozenset[str],
        candidate: ResolvedModel,
        billing: BillingContext,
        check_live: Callable[[], Awaitable[bool]],
        cancel_event: asyncio.Event,
        read_timeout: float | None = None,
        on_usage: WorkspaceUsageHandler | None = None,
    ):
        validate_codex_responses_endpoint(candidate)
        if read_timeout is None:
            read_timeout = get_settings().ai_api_timeout_seconds
        if (
            type(task_id) is not int
            or task_id <= 0
            or type(execution_round) is not int
            or execution_round < 0
            or not CodexResponsesIdentity(
                task_id, session_id, session_id, candidate.model.model_id
            ).matches_billing(billing)
            or not isinstance(mode, CodexApprovalMode)
            or not allowed_tools
            or not allowed_tools <= WORKSPACE_TOOLS
            or not candidate.model.capabilities.tools
            or not candidate.model.capabilities.token_usage
            or not math.isfinite(read_timeout)
            or read_timeout <= 0
        ):
            raise CodexResponsesRejected("Workspace provider scope is invalid")
        self._task_id = task_id
        self._round = execution_round
        self._session_id = session_id
        self._mode = mode
        self._allowed_tools = allowed_tools
        self._candidate = deepcopy(candidate)
        self._billing = billing
        self._check_live = check_live
        self._cancel = cancel_event
        self._read_timeout = read_timeout
        self._on_usage = on_usage
        self._next_ordinal = 0
        self._active = False
        self._failed = False
        self._previous_calls: dict[str, bytes] = {}

    def advance_after_steering(self, ordinal: int) -> None:
        if self._active or ordinal != self._next_ordinal:
            raise CodexResponsesRejected("Workspace stream replacement is out of order")
        self._failed = False
        self._next_ordinal += 1

    async def forward(
        self,
        ordinal: int,
        payload: dict,
        *,
        client: httpx.AsyncClient,
        emit: Callable[[dict], Awaitable[None]],
        emit_read_progress: Callable[[], Awaitable[None]] | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> None:
        if (
            self._failed
            or self._active
            or type(ordinal) is not int
            or ordinal != self._next_ordinal
        ):
            raise CodexResponsesRejected("Workspace provider sequence does not match")
        self._active = True
        try:
            candidate = self._candidate
            try:
                body = project_workspace_request(
                    payload, candidate.model.model_id, self._mode, self._allowed_tools
                )
            except ToolWireRejected as exc:
                raise CodexResponsesRejected(str(exc)) from None
            if ordinal == 0 and "format" in body.get("text", {}):
                raise CodexResponsesRejected(
                    "Workspace reviewer request arrived before the first model request"
                )
            for item in body["input"]:
                if item["type"] in TOOL_INPUT and self._previous_calls.get(
                    item["call_id"]
                ) != _call_digest(item):
                    raise CodexResponsesRejected(
                        "Workspace input references an unverified provider tool call"
                    )
            response = _WorkspaceResponse(body["tools"], self._previous_calls)
            upstream_body = canonical(response.provider_request(body)).encode()
            if len(upstream_body) > _MAX_REQUEST_BYTES:
                raise CodexResponsesRejected("Managed workspace request is too large")
            identity = CodexResponsesIdentity(
                self._task_id,
                self._session_id,
                codex_workspace_call_id(
                    self._task_id, self._round, self._session_id, ordinal
                ),
                candidate.model.model_id,
            )
            meter = CodexResponsesCall(
                identity,
                billing=self._billing,
                provider_id=candidate.provider.id,
                account_id=candidate.account_id,
                check_live=self._check_live,
                cancel_event=cancel_event if cancel_event is not None else self._cancel,
                read_timeout=self._read_timeout,
            )

            async def forward_event(event: dict) -> None:
                if event["type"] == "response.completed":
                    # Tool events can reach Codex only from this durable terminal.
                    # Retain their identities even if steering closes the final socket.
                    response.remember_calls()
                    if self._on_usage is not None:
                        usage, _ = _provider_usage(event["response"].get("usage"))
                        await self._on_usage(identity.request_id, usage)
                await response.emit(event, emit)

            with sensitive_log_scope(
                candidate.credential, *candidate.endpoint.extra_headers.values()
            ):
                await meter.run(
                    identity,
                    open_frames=lambda: open_codex_responses(
                        client,
                        candidate,
                        upstream_body,
                        read_timeout=self._read_timeout,
                        check_event=response.check,
                    ),
                    emit=forward_event,
                    emit_read_progress=emit_read_progress,
                )
        except BaseException:
            self._failed = True
            raise
        else:
            self._next_ordinal += 1
        finally:
            self._active = False
