"""Bounded JSONL admission for the daemon-owned Codex backend profile."""

from __future__ import annotations

import json
import re
from typing import Literal

from pydantic import Field, StrictStr

from .errors import InvalidRequestError, PolicyDeniedError
from .models import REQUEST_ID_PATTERN, WORKSPACE_KEY_PATTERN, StrictModel

BACKEND = "codex_app_server"
BACKEND_ARGV = ("/usr/local/bin/codex", "app-server", "--listen", "stdio://")
MAX_LINE_BYTES = 64 * 1024
_ID_RE = re.compile(r"[A-Za-z0-9_.-]{1,128}")
_THREAD_DEFAULTS = {
    "cwd": "/workspace",
    "sandbox": "read-only",
    "approvalPolicy": "never",
}
_TURN_POLICY = {
    "type": "readOnly",
    "access": {
        "type": "restricted",
        "includePlatformDefaults": False,
        "readableRoots": ["/workspace"],
    },
}


class ManagedBackendStart(StrictModel):
    backend: Literal["codex_app_server"]
    request_id: StrictStr = Field(pattern=REQUEST_ID_PATTERN)
    workspace_key: StrictStr = Field(pattern=WORKSPACE_KEY_PATTERN)


def _unique_object(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate field")
    return fields


def _invalid_number(_value):
    raise ValueError("invalid JSON number")


def parse_line(data: bytes, maximum_bytes: int) -> dict:
    if (
        not isinstance(data, bytes)
        or len(data) > maximum_bytes
        or not data.endswith(b"\n")
        or b"\n" in data[:-1]
    ):
        raise InvalidRequestError("backend requires one bounded JSONL frame")
    try:
        frame = json.loads(
            data.decode(),
            object_pairs_hook=_unique_object,
            parse_constant=_invalid_number,
        )
    except ValueError, RecursionError:
        raise InvalidRequestError("backend JSONL frame is invalid") from None
    if not isinstance(frame, dict):
        raise InvalidRequestError("backend JSONL frame must be an object")
    return frame


def _identifier(value) -> bool:
    return isinstance(value, str) and bool(_ID_RE.fullmatch(value))


def _policy_denied() -> PolicyDeniedError:
    return PolicyDeniedError("frame is outside the managed Codex policy")


def _is_denial(frame: dict) -> bool:
    request_id = frame.get("id")
    if type(request_id) is not int and not _identifier(request_id):
        return False
    if frame.keys() == {"id", "result"}:
        return frame["result"] in (
            {"decision": "decline"},
            {"permissions": {}, "scope": "turn"},
        )
    return frame.keys() == {"id", "error"} and frame["error"] == {
        "code": -32601,
        "message": "Server request declined",
    }


def validate_input(data: bytes, maximum_bytes: int, models: frozenset[str]) -> None:
    """Only allow the fixed client handshake, read-only turns and denials."""
    frame = parse_line(data, maximum_bytes)
    if "method" not in frame:
        if not _is_denial(frame):
            raise _policy_denied()
        return
    method, params = frame.get("method"), frame.get("params")
    if method == "initialized" and frame == {"method": method, "params": {}}:
        return
    if (
        frame.keys() != {"method", "id", "params"}
        or type(frame.get("id")) is not int
        or not 0 < frame["id"] < 2**53
        or not isinstance(params, dict)
    ):
        raise _policy_denied()
    if method == "initialize" and params == {
        "clientInfo": {"name": "sakura_ai", "title": "Sakura AI", "version": "0.1"},
    }:
        return
    model = params.get("model")
    if method == "thread/start" and _identifier(model) and model in models:
        if params == {**_THREAD_DEFAULTS, "model": model}:
            return
    if (
        method == "turn/interrupt"
        and params.keys() == {"threadId", "turnId"}
        and all(_identifier(params[key]) for key in params)
    ):
        return
    if method == "turn/start" and params.keys() == {
        "threadId",
        "input",
        "approvalPolicy",
        "sandboxPolicy",
    }:
        inputs = params["input"]
        if (
            _identifier(params["threadId"])
            and params["approvalPolicy"] == "never"
            and params["sandboxPolicy"] == _TURN_POLICY
            and params["sandboxPolicy"]["access"]["includePlatformDefaults"] is False
            and isinstance(inputs, list)
            and len(inputs) == 1
            and isinstance(inputs[0], dict)
            and inputs[0].keys() == {"type", "text"}
            and inputs[0]["type"] == "text"
            and isinstance(inputs[0]["text"], str)
        ):
            return
    # Persistent thread resume needs a separate, proven workspace ownership
    # contract. Neither thread/resume nor general command/config RPCs pass.
    raise _policy_denied()
