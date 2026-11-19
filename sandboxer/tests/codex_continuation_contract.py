"""The single-tool continuation contract used by the pinned native fixture.

This in-process evidence is test-only. Production admission also needs a
durable metered receipt and the currently owned task, account and lease.
"""

import json
import re

_IDENTIFIER = re.compile(r"[A-Za-z0-9_.-]{1,128}")
_OUTPUT_ID = re.compile(r"fco_[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")


class ContinuationRejected(ValueError):
    """A proposed native continuation is outside the recorded test scope."""


def _canonical(value) -> str:
    try:
        return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except TypeError, ValueError, RecursionError:
        raise ContinuationRejected("Invalid JSON continuation evidence") from None


def _unique_keys(pairs):
    values = dict(pairs)
    if len(values) != len(pairs):
        raise ValueError("Duplicate argument key")
    return values


def _invalid_number(_token):
    raise ValueError("Nonfinite JSON number")


def decode_object(raw: bytes | str) -> dict:
    try:
        value = json.loads(
            raw, object_pairs_hook=_unique_keys, parse_constant=_invalid_number
        )
    except TypeError, ValueError, RecursionError:
        raise ContinuationRejected("Invalid JSON continuation evidence") from None
    if not isinstance(value, dict):
        raise ContinuationRejected("Continuation evidence must be a JSON object")
    return value


def _valid_identifier(value) -> bool:
    return isinstance(value, str) and bool(_IDENTIFIER.fullmatch(value))


class SingleToolContinuation:
    """Freeze one observed tool call and accept its exact text result once."""

    def __init__(
        self,
        first_request: dict,
        *,
        model: str,
        tool: str,
        thread_id: str,
        turn_id: str,
        provider_call: dict,
        native_call: dict,
    ):
        # The first request and provider call come from the already admitted
        # fixture request/response. Do not derive either from the continuation.
        base = first_request.get("input")
        metadata = first_request.get("client_metadata")
        declarations = first_request.get("tools")
        if (
            first_request.get("model") != model
            or first_request.get("stream") is not True
            or first_request.get("store") is not False
            or "previous_response_id" in first_request
            or not isinstance(base, list)
            or not base
            or any(
                not isinstance(item, dict) or item.get("type") != "message"
                for item in base
            )
            or not isinstance(metadata, dict)
            or not _valid_identifier(thread_id)
            or not _valid_identifier(turn_id)
            or metadata.get("thread_id") != thread_id
            or metadata.get("session_id") != thread_id
            or metadata.get("turn_id") != turn_id
            or metadata.get("root_turn_id") != turn_id
            or not isinstance(declarations, list)
            or sum(
                isinstance(item, dict)
                and item.get("type") == "function"
                and item.get("name") == tool
                for item in declarations
            )
            != 1
        ):
            raise ContinuationRejected(
                "Initial request is outside the admitted fixture scope"
            )

        if (
            provider_call.keys()
            != {"type", "id", "call_id", "name", "arguments", "status"}
            or provider_call["type"] != "function_call"
            or provider_call["status"] != "completed"
            or provider_call["name"] != tool
            or not _valid_identifier(provider_call["id"])
            or not _valid_identifier(provider_call["call_id"])
            or not isinstance(provider_call["arguments"], str)
        ):
            raise ContinuationRejected(
                "Provider call is outside the admitted tool scope"
            )
        arguments = decode_object(provider_call["arguments"])
        params = native_call.get("params")
        rpc_id = native_call.get("id")
        if (
            native_call.keys() != {"id", "method", "params"}
            or native_call["method"] != "item/tool/call"
            or not (
                type(rpc_id) is int and 0 <= rpc_id < 2**53 or _valid_identifier(rpc_id)
            )
            or not isinstance(params, dict)
            or set(params)
            - {"threadId", "turnId", "callId", "tool", "arguments", "namespace"}
            or params.get("namespace") is not None
            or params.get("threadId") != thread_id
            or params.get("turnId") != turn_id
            or params.get("tool") != tool
            or params.get("callId") != provider_call["call_id"]
            or _canonical(params.get("arguments")) != _canonical(arguments)
        ):
            raise ContinuationRejected(
                "Observed native call does not match provider evidence"
            )

        self._base = _canonical(base)
        self._messages = len(base)
        self._envelope = _canonical(
            {key: value for key, value in first_request.items() if key != "input"}
        )
        self._function_call = _canonical(provider_call)
        self._call_id = provider_call["call_id"]
        self._rpc_id = rpc_id
        self._result = None
        self._state = "waiting_result"

    def admit_reply(self, reply: dict) -> None:
        if self._state != "waiting_result":
            raise ContinuationRejected("Tool result can no longer be admitted")
        result = reply.get("result")
        if (
            reply.keys() != {"id", "result"}
            or type(reply["id"]) is not type(self._rpc_id)
            or reply["id"] != self._rpc_id
            or not isinstance(result, dict)
            or result.keys() != {"success", "contentItems"}
            or result["success"] is not True
            or not isinstance(result["contentItems"], list)
            or len(result["contentItems"]) != 1
        ):
            raise ContinuationRejected(
                "Tool result does not match the admitted native call"
            )
        item = result["contentItems"][0]
        if (
            not isinstance(item, dict)
            or item.keys() != {"type", "text"}
            or item["type"] != "inputText"
            or not isinstance(item["text"], str)
            or not item["text"]
        ):
            raise ContinuationRejected("Tool result must be one admitted text item")
        self._result = item["text"]
        self._state = "ready"

    def admit_request(self, request: dict) -> None:
        if self._state != "ready":
            raise ContinuationRejected(
                "No unused admitted tool result for continuation"
            )
        supplied = request.get("input")
        if (
            not isinstance(supplied, list)
            or len(supplied) != self._messages + 2
            or _canonical(
                {key: value for key, value in request.items() if key != "input"}
            )
            != self._envelope
            or _canonical(supplied[: self._messages]) != self._base
            or _canonical(supplied[-2]) != self._function_call
        ):
            raise ContinuationRejected(
                "Continuation changed the original request or confirmed call"
            )
        output = supplied[-1]
        if (
            not isinstance(output, dict)
            or output.keys() != {"type", "id", "call_id", "output"}
            or output["type"] != "function_call_output"
            or output["call_id"] != self._call_id
            or not isinstance(output["id"], str)
            or not _OUTPUT_ID.fullmatch(output["id"])
            or output["output"] != self._result
        ):
            raise ContinuationRejected(
                "Continuation did not carry the admitted text result"
            )
        # The guest's output item ID is wire syntax only. It is never a
        # platform attempt identity, an idempotency key or usage evidence.
        self._state = "used"

    def revoke(self) -> None:
        self._state = "revoked"
        self._result = None
