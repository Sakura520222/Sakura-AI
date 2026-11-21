"""Wire admission for one app-owned, read-only Codex dynamic tool."""

from __future__ import annotations

import json
import re

from pydantic import BaseModel, ConfigDict, Field, StrictStr, model_validator

_ID = re.compile(r"[A-Za-z0-9_.-]{1,128}")
_RESULT_ID = re.compile(r"fco_[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")
_ARG_LIMIT = 16 * 1024
_TOOL_RESULT_BYTES = 32 * 1024
CHAT_EVIDENCE_TOOL = "sakura_cloud_task_evidence"


class ToolWireRejected(ValueError):
    """Tool evidence failed the managed wire contract."""


class CodexChatScope(BaseModel):
    """An App-owned Chat turn, with no repository or user data on the wire."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    conversation_id: StrictStr = Field(
        pattern=r"^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$"
    )
    turn_id: StrictStr = Field(
        pattern=r"^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$"
    )


class CodexReadToolSpec(BaseModel):
    """App-supplied declaration covered by the deployment registration grant."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    name: StrictStr = Field(pattern=r"^sakura_[a-z0-9_]{1,48}$")
    description: StrictStr = Field(min_length=1, max_length=256)
    input_schema: dict

    @model_validator(mode="after")
    def bounded_schema(self):
        if (
            self.input_schema.get("type") != "object"
            or self.input_schema.get("additionalProperties") is not False
            or not isinstance(self.input_schema.get("properties"), dict)
            or len(canonical(self.input_schema)) > 2048
        ):
            raise ValueError("managed tool schema is not bounded")
        return self

    def native(self) -> dict:
        return {
            "type": "function",
            "name": self.name,
            "description": self.description,
            "inputSchema": self.input_schema,
        }

    def provider(self) -> dict:
        return {
            "type": "function",
            "name": self.name,
            "description": self.description,
            "parameters": self.input_schema,
            "strict": False,
        }


def canonical(value: object) -> str:
    try:
        return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except TypeError, ValueError, RecursionError:
        raise ToolWireRejected("managed tool evidence is not valid JSON") from None


def _unique_keys(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("duplicate key")
    return value


def _invalid_number(_value):
    raise ValueError("nonfinite number")


def tool_arguments(value: object, *, limit: int = _ARG_LIMIT) -> dict:
    if not isinstance(value, str) or len(value) > limit:
        raise ToolWireRejected("managed tool arguments are invalid")
    try:
        parsed = json.loads(
            value, object_pairs_hook=_unique_keys, parse_constant=_invalid_number
        )
    except ValueError, RecursionError:
        raise ToolWireRejected("managed tool arguments are invalid") from None
    if not isinstance(parsed, dict):
        raise ToolWireRejected("managed tool arguments are not an object")
    canonical(parsed)
    return parsed


def _identifier(value: object) -> bool:
    return isinstance(value, str) and bool(_ID.fullmatch(value))


def _matches_continued_item(provider: dict, native: object) -> bool:
    if canonical(provider) == canonical(native):
        return True
    if (
        provider.get("type") != "reasoning"
        or not isinstance(native, dict)
        or native.get("type") != "reasoning"
    ):
        return False
    # Codex 0.170.0 drops the response status when serializing reasoning as
    # input, and can add explicit nulls for omitted optional fields.
    expected = {key: value for key, value in provider.items() if key != "status"}
    for key in ("content", "encrypted_content"):
        if key in native:
            expected.setdefault(key, None)
    return canonical(expected) == canonical(native)


_NATIVE_FUNCTIONS = frozenset(
    {
        "exec_command",
        "write_stdin",
        "request_user_input",
        "view_image",
        "get_goal",
        "create_goal",
        "update_goal",
    }
)


# The pinned binary offers this fixed group for fallback model metadata.
# It is recognized only as an envelope declaration and removed before egress.
_NATIVE_COLLAB_DECLARATIONS = frozenset(
    {
        "close_agent",
        "resume_agent",
        "send_input",
        "spawn_agent",
        "wait_agent",
    }
)


def _is_native_function_declaration(tool: object, names: frozenset[str]) -> bool:
    return (
        isinstance(tool, dict)
        and set(tool) == {"type", "name", "description", "parameters", "strict"}
        and tool["type"] == "function"
        and isinstance(tool["name"], str)
        and tool["name"] in names
        and isinstance(tool["description"], str)
        and isinstance(tool["parameters"], dict)
        and type(tool["strict"]) is bool
    )


def is_native_declaration(tool: object) -> bool:
    if not isinstance(tool, dict) or not isinstance(tool.get("description"), str):
        return False
    kind = tool.get("type")
    if kind == "function":
        return _is_native_function_declaration(tool, _NATIVE_FUNCTIONS)
    if kind == "namespace":
        declarations = tool.get("tools")
        return (
            set(tool) == {"type", "name", "description", "tools"}
            and tool["name"] == "multi_agent_v1"
            and isinstance(declarations, list)
            and len(declarations) == len(_NATIVE_COLLAB_DECLARATIONS)
            and all(
                _is_native_function_declaration(member, _NATIVE_COLLAB_DECLARATIONS)
                for member in declarations
            )
            and {member["name"] for member in declarations}
            == _NATIVE_COLLAB_DECLARATIONS
        )
    if kind == "custom":
        return (
            set(tool) == {"type", "name", "description", "format"}
            and tool["name"] == "apply_patch"
            and isinstance(tool["format"], dict)
        )
    return (
        kind == "tool_search"
        and set(tool) == {"type", "description", "execution", "parameters"}
        and isinstance(tool["execution"], str)
        and isinstance(tool["parameters"], dict)
    )


class CodexToolExchange:
    """Fence a second request against the first response and the native RPC."""

    def __init__(self, tool: CodexReadToolSpec, first_request: dict) -> None:
        metadata = first_request.get("client_metadata")
        messages = first_request.get("input")
        if (
            not isinstance(metadata, dict)
            or not isinstance(messages, list)
            or not messages
        ):
            raise ToolWireRejected("managed tool request has no native turn identity")
        thread, turn = metadata.get("thread_id"), metadata.get("turn_id")
        if (
            not _identifier(thread)
            or not _identifier(turn)
            or metadata.get("session_id") != thread
            or metadata.get("root_turn_id") != turn
        ):
            raise ToolWireRejected("managed tool request has no native turn identity")
        self.tool = tool
        self._thread, self._turn = thread, turn
        self._request_inputs = canonical(messages)
        self._input_count = len(messages)
        self._request_fields = self._fields(first_request)
        self._announced: tuple[str, str] | None = None
        self._completed_output: tuple[dict, ...] = ()
        self.call: dict | None = None
        self._arguments: str | None = None
        self._rpc_id: str | int | None = None
        self._accepted_text: str | None = None

    @staticmethod
    def _fields(request: dict) -> str:
        return canonical(
            {key: value for key, value in request.items() if key != "input"}
        )

    def check_provider_item(self, item: dict, *, complete: bool) -> None:
        if (
            item.keys() != {"type", "id", "call_id", "name", "arguments", "status"}
            or item["type"] != "function_call"
            or item["name"] != self.tool.name
            or not _identifier(item["id"])
            or not _identifier(item["call_id"])
            or item["status"] != ("completed" if complete else "in_progress")
        ):
            raise ToolWireRejected("managed provider function is not admitted")
        pair = (item["id"], item["call_id"])
        if not complete:
            if self._announced is not None or item["arguments"] != "":
                raise ToolWireRejected(
                    "managed provider function was already announced"
                )
            self._announced = pair
            return
        if self.call is not None or self._announced != pair:
            raise ToolWireRejected(
                "managed provider function completion is not admitted"
            )
        arguments = canonical(tool_arguments(item["arguments"]))
        if self._arguments is not None and arguments != self._arguments:
            raise ToolWireRejected("managed provider function arguments changed")
        self.call = item.copy()
        self._arguments = arguments

    def check_provider_arguments(self, event: dict) -> None:
        if (
            self._announced is None
            or self.call is not None
            or event.get("item_id") != self._announced[0]
            or not isinstance(event.get("output_index"), int)
        ):
            raise ToolWireRejected(
                "managed provider arguments are not associated with a call"
            )
        if event["type"] == "response.function_call_arguments.delta":
            if self._arguments is not None or not isinstance(event.get("delta"), str):
                raise ToolWireRejected(
                    "managed provider argument delta is not admitted"
                )
        else:
            if (
                self._arguments is not None
                or event.get("name", self.tool.name) != self.tool.name
            ):
                raise ToolWireRejected("managed provider arguments already completed")
            self._arguments = canonical(tool_arguments(event.get("arguments")))

    def record_completed_output(self, output: list) -> None:
        calls = [item for item in output if item.get("type") == "function_call"]
        if (
            self._announced is not None
            and self.call is None
            or calls != ([self.call] if self.call is not None else [])
        ):
            raise ToolWireRejected(
                "terminal provider output disagrees with the observed call"
            )
        self._completed_output = tuple(output)

    def observe_native_call(self, frame: dict) -> None:
        arguments, method_id = frame.get("params"), frame.get("id")
        if (
            self.call is None
            or self._rpc_id is not None
            or not self._completed_output
            or frame.keys() != {"id", "method", "params"}
            or not (
                type(method_id) is int
                and 0 <= method_id < 2**53
                or _identifier(method_id)
            )
            or not isinstance(arguments, dict)
            or set(arguments)
            - {"threadId", "turnId", "callId", "tool", "arguments", "namespace"}
            or arguments.get("threadId") != self._thread
            or arguments.get("turnId") != self._turn
            or arguments.get("callId") != self.call["call_id"]
            or arguments.get("tool") != self.tool.name
            or arguments.get("namespace") is not None
            or canonical(arguments.get("arguments")) != self._arguments
        ):
            raise ToolWireRejected("native tool call is outside its provider evidence")
        self._rpc_id = method_id

    def admit_native_reply(self, frame: dict) -> None:
        result = frame.get("result")
        if (
            self._rpc_id is None
            or self._accepted_text is not None
            or frame.keys() != {"id", "result"}
            or type(frame.get("id")) is not type(self._rpc_id)
            or frame["id"] != self._rpc_id
            or not isinstance(result, dict)
            or result.keys() != {"success", "contentItems"}
            or result["success"] is not True
            or not isinstance(result["contentItems"], list)
            or len(result["contentItems"]) != 1
        ):
            raise ToolWireRejected("native tool reply is not admitted")
        item = result["contentItems"][0]
        if (
            not isinstance(item, dict)
            or item.keys() != {"type", "text"}
            or item["type"] != "inputText"
            or not isinstance(item["text"], str)
            or not item["text"]
            or len(item["text"].encode()) > _TOOL_RESULT_BYTES
        ):
            raise ToolWireRejected("native tool reply must be one bounded text item")
        self._accepted_text = item["text"]

    def validate_continuation(self, request: dict) -> tuple[int, tuple[dict, ...]]:
        inputs = request.get("input")
        if (
            self._accepted_text is None
            or self.call is None
            or not isinstance(inputs, list)
            or len(inputs) != self._input_count + len(self._completed_output) + 1
            or self._fields(request) != self._request_fields
            or canonical(inputs[: self._input_count]) != self._request_inputs
            or not all(
                _matches_continued_item(provider, native)
                for provider, native in zip(
                    self._completed_output, inputs[self._input_count : -1], strict=True
                )
            )
        ):
            raise ToolWireRejected(
                "managed continuation does not match the admitted input"
            )
        result = inputs[-1]
        if (
            not isinstance(result, dict)
            or result.keys() != {"type", "id", "call_id", "output"}
            or result["type"] != "function_call_output"
            or result["call_id"] != self.call["call_id"]
            or not isinstance(result["id"], str)
            or not _RESULT_ID.fullmatch(result["id"])
            or result["output"] != self._accepted_text
        ):
            raise ToolWireRejected(
                "managed continuation does not carry the admitted tool result"
            )
        return self._input_count, (*self._completed_output, result)
