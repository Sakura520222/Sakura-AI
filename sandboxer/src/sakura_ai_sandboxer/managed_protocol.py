"""Bounded JSONL admission for daemon-owned backend profiles."""

from __future__ import annotations

import json
import re
from typing import Literal

from pydantic import Field, StrictStr

from .claude_enrollment import CLAUDE_BACKEND, CLAUDE_CLI_VERSION, CLAUDE_INIT_ID
from .codex_approvals import PROTECTED_TEXT_APPROVALS
from .codex_tool_policy import CodexReadToolSpec
from .errors import InvalidRequestError, PolicyDeniedError
from .models import REQUEST_ID_PATTERN, WORKSPACE_KEY_PATTERN, StrictModel
from .opencode_enrollment import OPENCODE_VERSION

BACKEND = "codex_app_server"
BACKEND_ARGV = ("/usr/local/bin/codex", "app-server", "--listen", "stdio://")
OPENCODE_BACKEND = "opencode_acp"
OPENCODE_PROTOCOL = 1
OPENCODE_BACKEND_ARGV = (
    "/usr/local/bin/opencode",
    "acp",
    "--cwd",
    "/workspace",
    "--hostname",
    "127.0.0.1",
    "--port",
    "0",
    "--no-mdns",
)
CLAUDE_BACKEND_ARGV = (
    "/usr/local/bin/claude",
    "--system-prompt",
    "",
    "--output-format",
    "stream-json",
    "--verbose",
    "--input-format",
    "stream-json",
    "--permission-mode",
    "dontAsk",
    "--tools",
    "",
    "--setting-sources",
    "",
    "--strict-mcp-config",
    "--mcp-config",
    '{"mcpServers":{}}',
    "--no-session-persistence",
    "--disable-slash-commands",
    "--settings",
    '{"disableAllHooks":true}',
)
MANAGED_BACKEND_ARGV = {
    BACKEND: BACKEND_ARGV,
    OPENCODE_BACKEND: OPENCODE_BACKEND_ARGV,
    CLAUDE_BACKEND: CLAUDE_BACKEND_ARGV,
}
MAX_LINE_BYTES = 64 * 1024
_ID_RE = re.compile(r"[A-Za-z0-9_.-]{1,128}")
_TEXT_APPROVAL_FIELDS = PROTECTED_TEXT_APPROVALS.rpc_fields()
_THREAD_DEFAULTS = {
    "cwd": "/workspace",
    "sandbox": "read-only",
    **_TEXT_APPROVAL_FIELDS,
}
_TURN_POLICY = {"type": "readOnly", "networkAccess": False}


class ManagedBackendStart(StrictModel):
    backend: Literal["codex_app_server", "opencode_acp", "claude_code_init"]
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


def validate_opencode_initialize(
    data: bytes, maximum_bytes: int, sequence: int
) -> None:
    frame = parse_line(data, maximum_bytes)
    if sequence != 0 or frame != {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": OPENCODE_PROTOCOL,
            "clientCapabilities": {
                "fs": {"readTextFile": False, "writeTextFile": False},
                "terminal": False,
            },
        },
    }:
        raise PolicyDeniedError(
            "frame is outside the managed OpenCode initialization policy"
        )
    caps = frame["params"]["clientCapabilities"]
    if (
        type(frame["id"]) is not int
        or type(frame["params"]["protocolVersion"]) is not int
        or caps["terminal"] is not False
        or caps["fs"]["readTextFile"] is not False
        or caps["fs"]["writeTextFile"] is not False
    ):
        raise PolicyDeniedError(
            "frame is outside the managed OpenCode initialization policy"
        )


def opencode_initialize_response(frame: dict) -> str:
    result = frame.get("result")
    agent = result.get("agentInfo") if isinstance(result, dict) else None
    if (
        frame.keys() != {"jsonrpc", "id", "result"}
        or frame["jsonrpc"] != "2.0"
        or type(frame["id"]) is not int
        or frame["id"] != 1
        or not isinstance(agent, dict)
        or agent.get("name") != "OpenCode"
        or agent.get("version") != OPENCODE_VERSION
        or type(result.get("protocolVersion")) is not int
        or result["protocolVersion"] != OPENCODE_PROTOCOL
    ):
        raise InvalidRequestError("OpenCode did not return the pinned ACP identity")
    # Initialization-only mode publishes no peer messages or advertised capabilities.
    return (
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "result": {
                    "protocolVersion": OPENCODE_PROTOCOL,
                    "agentInfo": {"name": "OpenCode", "version": OPENCODE_VERSION},
                },
            }
        )
        + "\n"
    )


def validate_claude_initialize(data: bytes, maximum_bytes: int, sequence: int) -> None:
    if sequence != 0 or parse_line(data, maximum_bytes) != {
        "type": "control_request",
        "request_id": CLAUDE_INIT_ID,
        "request": {"subtype": "initialize", "hooks": None},
    }:
        raise PolicyDeniedError(
            "frame is outside the managed Claude initialization policy"
        )


def claude_startup_notice(frame: dict) -> bool:
    return (
        frame.keys() == {"type", "subtype", "event", "session_id", "uuid"}
        and frame.get("type") == "system"
        and frame.get("subtype") == "ui_invalidate"
    )


def claude_initialize_response(frame: dict) -> str:
    reply = frame.get("response")
    details = reply.get("response") if isinstance(reply, dict) else None
    if (
        frame.keys() != {"type", "response"}
        or frame["type"] != "control_response"
        or not isinstance(details, dict)
        or reply.get("subtype") != "success"
        or reply.get("request_id") != CLAUDE_INIT_ID
        or reply.get("pending_permission_requests") not in (None, [])
        or reply.get("pending_user_dialog_requests") not in (None, [])
        or details.get("claude_code_version") != CLAUDE_CLI_VERSION
        or details.get("current_permission_mode") != "dontAsk"
    ):
        raise InvalidRequestError(
            "Claude Code did not return the pinned SDK control identity"
        )
    return (
        json.dumps(
            {
                "type": "control_response",
                "response": {
                    "subtype": "success",
                    "request_id": CLAUDE_INIT_ID,
                    "response": {
                        "claude_code_version": CLAUDE_CLI_VERSION,
                        "current_permission_mode": "dontAsk",
                    },
                },
            }
        )
        + "\n"
    )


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


def is_read_tool_reply(frame: dict) -> bool:
    result = frame.get("result")
    return (
        frame.keys() == {"id", "result"}
        and isinstance(result, dict)
        and result.keys() == {"success", "contentItems"}
        and result["success"] is True
    )


def validate_input(
    data: bytes,
    maximum_bytes: int,
    models: frozenset[str],
    *,
    read_tool: CodexReadToolSpec | None = None,
) -> None:
    """Only allow the fixed client handshake, read-only turns and denials."""
    frame = parse_line(data, maximum_bytes)
    if "method" not in frame:
        if not _is_denial(frame) and not (
            read_tool is not None and is_read_tool_reply(frame)
        ):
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
    initialize = {
        "clientInfo": {"name": "sakura_ai", "title": "Sakura AI", "version": "0.1"},
    }
    if read_tool is not None:
        initialize["capabilities"] = {"experimentalApi": True}
    if method == "initialize" and params == initialize:
        return
    model = params.get("model")
    if method == "thread/start" and _identifier(model) and model in models:
        expected = {**_THREAD_DEFAULTS, "model": model}
        if read_tool is not None:
            expected.update(ephemeral=True, dynamicTools=[read_tool.native()])
        if params == expected:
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
        "sandboxPolicy",
        *_TEXT_APPROVAL_FIELDS,
    }:
        inputs = params["input"]
        if (
            _identifier(params["threadId"])
            and all(
                params[key] == value for key, value in _TEXT_APPROVAL_FIELDS.items()
            )
            and params["sandboxPolicy"] == _TURN_POLICY
            and params["sandboxPolicy"]["networkAccess"] is False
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
