"""Bounded upstream Responses frames for the managed, text-only backend lane."""

from __future__ import annotations

import json
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from urllib.parse import urlsplit

import httpx

from backend.core.ai_protocol.adapters.openai_responses import OpenAIResponsesAdapter
from backend.core.ai_protocol.models import ProtocolFamily, ResolvedModel
from backend.core.log_context import traced_operation
from backend.services.codex_responses_meter import CodexResponsesRejected
from sandboxer.src.sakura_ai_sandboxer.codex_tool_policy import (
    CodexReadToolSpec,
    ToolWireRejected,
    canonical,
    tool_arguments,
)

_MAX_REQUEST_BYTES = 1024 * 1024
_MAX_FRAME_BYTES = 256 * 1024
_INPUT_ROLES = frozenset({"developer", "system", "user", "assistant"})
_PART_TYPES = frozenset({"input_text", "output_text"})
_TEXT_REQUEST_FIELDS = frozenset(
    {"model", "input", "instructions", "stream", "store", "tools"}
)

_TEXT_EVENT_TYPES = frozenset(
    {
        "error",
        "response.created",
        "response.in_progress",
        "response.completed",
        "response.failed",
        "response.incomplete",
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


def _valid_text_item(item: object) -> bool:
    if (
        not isinstance(item, dict)
        or set(item) - {"type", "role", "content"}
        or item.get("type", "message") != "message"
        or not isinstance(item.get("role"), str)
        or item["role"] not in _INPUT_ROLES
    ):
        return False
    content = item.get("content")
    return isinstance(content, str) or (
        isinstance(content, list)
        and bool(content)
        and all(
            isinstance(part, dict)
            and set(part) == {"type", "text"}
            and isinstance(part["type"], str)
            and part["type"] in _PART_TYPES
            and isinstance(part["text"], str)
            for part in content
        )
    )


def _request_body(
    payload: dict,
    model_id: str,
    *,
    read_tool: CodexReadToolSpec | None = None,
    prefix_count: int | None = None,
) -> bytes:
    declarations = (
        [read_tool.provider()] if read_tool is not None and prefix_count is None else []
    )
    if (
        not isinstance(payload, dict)
        or set(payload) - _TEXT_REQUEST_FIELDS
        or payload.get("model") != model_id
        or payload.get("stream", True) is not True
        or payload.get("store", False) is not False
        or payload.get("tools", []) != declarations
        or not isinstance(payload.get("instructions", ""), str)
    ):
        raise CodexResponsesRejected(
            "Managed Responses request is outside text-only scope"
        )
    source = payload.get("input")
    if prefix_count is not None:
        if (
            read_tool is None
            or not isinstance(source, list)
            or not 0 < prefix_count < len(source)
        ):
            raise CodexResponsesRejected("Managed continuation input does not match")
        source = source[:prefix_count]
    if not (
        isinstance(source, str)
        and bool(source)
        or isinstance(source, list)
        and bool(source)
        and all(map(_valid_text_item, source))
    ):
        raise CodexResponsesRejected(
            "Managed Responses input must contain only text messages"
        )
    try:
        data = json.dumps(
            {**payload, "stream": True, "store": False},
            ensure_ascii=False,
        ).encode("utf-8")
    except ValueError, UnicodeError:
        raise CodexResponsesRejected("Invalid managed Responses text input") from None
    if len(data) > _MAX_REQUEST_BYTES:
        raise CodexResponsesRejected("Managed Responses request is too large")
    return data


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


def _tool_output_item(item: object, tool: CodexReadToolSpec | None) -> bool:
    if (
        tool is None
        or not isinstance(item, dict)
        or item.keys() != {"type", "id", "call_id", "name", "arguments", "status"}
        or item["type"] != "function_call"
        or item["name"] != tool.name
        or not all(
            isinstance(item[key], str) and 0 < len(item[key]) <= 128
            for key in ("id", "call_id")
        )
    ):
        return False
    if item["status"] == "in_progress":
        return item["arguments"] == ""
    if item["status"] != "completed":
        return False
    try:
        tool_arguments(item["arguments"])
    except ToolWireRejected:
        return False
    return True


def _ensure_text_event(
    event: dict, *, read_tool: CodexReadToolSpec | None = None
) -> None:
    kind = event.get("type")
    if not isinstance(kind, str):
        raise CodexResponsesRejected("Managed Responses event type is missing")
    if kind not in _TEXT_EVENT_TYPES and (
        read_tool is None or kind not in _TOOL_ARGUMENT_EVENTS
    ):
        raise CodexResponsesRejected(
            "Managed Responses text lane rejected an unsupported event"
        )
    if kind in {"response.content_part.added", "response.content_part.done"}:
        part = event.get("part")
        if not _text_part(part):
            raise CodexResponsesRejected(
                "Managed Responses text lane rejected an unsupported content part"
            )
    if kind in {"response.output_item.added", "response.output_item.done"}:
        item = event.get("item")
        if not _text_output_item(item) and not _tool_output_item(item, read_tool):
            raise CodexResponsesRejected(
                "Managed Responses text lane rejected a tool item"
            )
    if kind in {"response.created", "response.completed"}:
        response = event.get("response")
        if isinstance(response, dict):
            output = response.get("output", [])
            tools = response.get("tools", [])
            if (
                tools != []
                and (
                    read_tool is None
                    or canonical(tools) != canonical([read_tool.provider()])
                )
                or not isinstance(output, list)
                or "attachments" in response
                or not all(
                    _text_output_item(item) or _tool_output_item(item, read_tool)
                    for item in output
                )
            ):
                raise CodexResponsesRejected(
                    "Managed Responses text lane rejected tool output"
                )


def _strip_null_tool_output_schema(event: dict) -> None:
    """Normalize an absent function result schema before checking the tool echo."""
    response = event.get("response")
    if not isinstance(response, dict):
        return
    tools = response.get("tools")
    if not isinstance(tools, list):
        return
    for tool in tools:
        if (
            isinstance(tool, dict)
            and tool.get("type") == "function"
            and tool.get("output_schema") is None
        ):
            tool.pop("output_schema", None)


async def _event_frames(
    chunks: AsyncIterator[bytes],
    *,
    read_tool: CodexReadToolSpec | None = None,
    check_event: Callable[[dict], None] | None = None,
) -> AsyncGenerator[dict | None]:
    line = bytearray()
    data = bytearray()
    async for chunk in chunks:
        if not chunk:
            continue
        # An incomplete SSE line is still real upstream read progress.
        yield None
        parts = chunk.split(b"\n")
        for index, part in enumerate(parts):
            if len(line) + len(data) + len(part) > _MAX_FRAME_BYTES:
                raise CodexResponsesRejected("Managed Responses event is too large")
            line.extend(part)
            if index == len(parts) - 1:
                continue
            field = bytes(line).removesuffix(b"\r")
            line.clear()
            if field.startswith(b"data:"):
                value = field[5:].removeprefix(b" ")
                if data:
                    data.extend(b"\n")
                data.extend(value)
            elif not field and data:
                if data == b"[DONE]":
                    return
                try:
                    event = json.loads(data)
                except ValueError, UnicodeError:
                    raise CodexResponsesRejected(
                        "Malformed upstream Responses event"
                    ) from None
                data.clear()
                if not isinstance(event, dict):
                    raise CodexResponsesRejected("Malformed upstream Responses event")
                _strip_null_tool_output_schema(event)
                if check_event is None:
                    _ensure_text_event(event, read_tool=read_tool)
                else:
                    check_event(event)
                yield event


def validate_codex_responses_endpoint(candidate: ResolvedModel) -> None:
    endpoint = candidate.endpoint
    source = urlsplit(endpoint.base_url)
    if (
        candidate.effective_protocol != ProtocolFamily.OPENAI_RESPONSES
        or not candidate.account_id
        or source.scheme != "https"
        or not source.hostname
        or source.username is not None
        or source.password is not None
        or source.query
        or source.fragment
        or endpoint.chat_path != "responses"
    ):
        raise CodexResponsesRejected("Managed Responses model endpoint is unavailable")


def prepare_codex_responses_request(
    candidate: ResolvedModel,
    payload: dict,
    *,
    read_tool: CodexReadToolSpec | None = None,
    prefix_count: int | None = None,
) -> bytes:
    """Validate untrusted input before a provider attempt is admitted."""
    validate_codex_responses_endpoint(candidate)
    return _request_body(
        payload,
        candidate.model.model_id,
        read_tool=read_tool,
        prefix_count=prefix_count,
    )


@traced_operation(events=True)
async def open_codex_responses(
    client: httpx.AsyncClient,
    candidate: ResolvedModel,
    body: bytes,
    *,
    read_timeout: float,
    read_tool: CodexReadToolSpec | None = None,
    check_event: Callable[[dict], None] | None = None,
) -> AsyncGenerator[dict | None]:
    """Send one validated request to the worker's already frozen model route."""
    endpoint = candidate.endpoint
    adapter = OpenAIResponsesAdapter()
    headers = adapter.build_headers(candidate.credential, endpoint)
    headers |= {"Accept": "text/event-stream", "Accept-Encoding": "identity"}
    async with client.stream(
        "POST",
        adapter.resolve_chat_url(endpoint),
        headers=headers,
        content=body,
        timeout=adapter.transport_timeout(read_timeout),
        follow_redirects=False,
    ) as response:
        if not response.is_success:
            raise CodexResponsesRejected(
                f"Managed Responses upstream returned HTTP {response.status_code}"
            )
        content_type = (
            response.headers.get("content-type", "").partition(";")[0].strip().lower()
        )
        encoding = response.headers.get("content-encoding", "").strip().lower()
        if content_type != "text/event-stream" or encoding not in {"", "identity"}:
            raise CodexResponsesRejected(
                "Managed Responses upstream did not return plain SSE"
            )
        async for frame in _event_frames(
            response.aiter_raw(), read_tool=read_tool, check_event=check_event
        ):
            yield frame
