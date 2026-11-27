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
from .opencode_profile import (
    OPENCODE_EMPTY_OR_SLASH_PROMPT,
    OPENCODE_PROTOCOL,
    OPENCODE_SESSION_ID,
)

BACKEND = "codex_app_server"
BACKEND_ARGV = ("/usr/local/bin/codex", "app-server", "--listen", "stdio://")
OPENCODE_BACKEND = "opencode_acp"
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
CLAUDE_MESSAGE_EVENT_TYPES = frozenset({
    "message_start", "content_block_start", "content_block_delta",
    "content_block_stop", "message_delta", "message_stop", "ping",
})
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


def opencode_initialize_response(frame: dict, *, metered: bool = False) -> str:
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
    projected = {
        "protocolVersion": OPENCODE_PROTOCOL,
        "agentInfo": {"name": "OpenCode", "version": OPENCODE_VERSION},
    }
    if metered:
        capabilities = result.get("agentCapabilities")
        projected["agentCapabilities"] = {
            "loadSession": isinstance(capabilities, dict)
            and capabilities.get("loadSession") is True
        }
    return json.dumps({"jsonrpc": "2.0", "id": 1, "result": projected}) + "\n"


class MeteredOpenCodeFrames:
    """One text prompt, optional native cancellation and one owned history read."""

    _METHODS = ("initialize", "session/new", "session/prompt", "session/load")

    def __init__(self) -> None:
        self._next_id = 1
        self._pending: int | None = None
        self._session: str | None = None
        self._cancelled = False

    @staticmethod
    def _session_id(value: object) -> str:
        if not isinstance(value, str) or not OPENCODE_SESSION_ID.fullmatch(value):
            raise PolicyDeniedError("managed OpenCode session identity is invalid")
        return value

    def admit_input(self, line: bytes, maximum: int, sequence: int) -> None:
        if self._next_id == 1:
            validate_opencode_initialize(line, maximum, sequence)
            self._pending = 1
            self._next_id = 2
            return
        data = parse_line(line, maximum)
        if data == {
            "jsonrpc": "2.0",
            "method": "session/cancel",
            "params": {"sessionId": self._session},
        }:
            if self._pending != 3 or self._cancelled:
                raise PolicyDeniedError("managed OpenCode cancellation is not pending")
            self._cancelled = True
            return
        if (
            self._pending is not None
            or self._next_id > len(self._METHODS)
            or data.keys() != {"jsonrpc", "id", "method", "params"}
            or data["jsonrpc"] != "2.0"
            or type(data["id"]) is not int
            or data["id"] != self._next_id
            or data["method"] != self._METHODS[self._next_id - 1]
            or not isinstance(params := data["params"], dict)
        ):
            raise PolicyDeniedError(
                "managed OpenCode input is outside the text profile"
            )
        filesystem = {"cwd": "/workspace", "mcpServers": []}
        if self._next_id == 2:
            valid = params == filesystem
        elif self._next_id == 4:
            valid = self._session is not None and params == filesystem | {
                "sessionId": self._session
            }
        else:
            parts = params.get("prompt")
            valid = (
                self._session is not None
                and params.keys() == {"sessionId", "prompt"}
                and params["sessionId"] == self._session
                and isinstance(parts, list)
                and len(parts) == 1
                and isinstance(part := parts[0], dict)
                and part.keys() == {"type", "text"}
                and part["type"] == "text"
                and isinstance(part["text"], str)
                and not OPENCODE_EMPTY_OR_SLASH_PROMPT.match(part["text"])
            )
        if not valid:
            raise PolicyDeniedError(
                "managed OpenCode input is outside the text profile"
            )
        self._pending = self._next_id
        self._next_id += 1

    def admit_output(self, frame: dict, line: bytes) -> str:
        pending = self._pending
        if pending is None or frame.get("jsonrpc") != "2.0":
            raise InvalidRequestError("managed OpenCode output has no current request")
        if pending == 1:
            output = opencode_initialize_response(frame, metered=True)
            self._pending = None
            return output
        if frame.get("method") == "session/update" and frame.keys() == {
            "jsonrpc",
            "method",
            "params",
        }:
            params = frame["params"]
            if not isinstance(params, dict) or not isinstance(
                params.get("update"), dict
            ):
                raise InvalidRequestError("managed OpenCode update is invalid")
            session = self._session_id(params.get("sessionId"))
            if self._session is not None and session != self._session:
                raise InvalidRequestError("managed OpenCode update crossed sessions")
            self._session = session
            return line.decode()
        if type(frame.get("id")) is not int or frame["id"] != pending:
            raise InvalidRequestError(
                "managed OpenCode output does not match its request"
            )
        if frame.keys() == {"id", "jsonrpc", "error"}:
            error = frame["error"]
            if not isinstance(error, dict) or type(error.get("code")) is not int:
                raise InvalidRequestError("managed OpenCode error is invalid")
            self._pending = None
            self._next_id = len(self._METHODS) + 1
            return (
                json.dumps(
                    {"id": pending, "jsonrpc": "2.0", "error": {"code": error["code"]}}
                )
                + "\n"
            )
        if frame.keys() != {"id", "jsonrpc", "result"} or not isinstance(
            result := frame["result"], dict
        ):
            raise InvalidRequestError("managed OpenCode result is invalid")
        if pending == 2:
            session = self._session_id(result.get("sessionId"))
            if self._session is not None and session != self._session:
                raise InvalidRequestError("managed OpenCode result crossed sessions")
            self._session = session
        elif "sessionId" in result and result["sessionId"] != self._session:
            raise InvalidRequestError("managed OpenCode result crossed sessions")
        self._pending = None
        return line.decode()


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


class MeteredClaudeFrames:
    """Admit the fixed initialization and one text prompt on this lease."""

    def __init__(self, session_id: str) -> None:
        self._session_id = session_id
        self._initialized = False
        self._prompt_received = False
        self._result_received = False

    @property
    def opening_session(self) -> bool:
        return not self._prompt_received

    def admit_input(self, data: bytes, maximum_bytes: int, sequence: int) -> None:
        if sequence == 0:
            validate_claude_initialize(data, maximum_bytes, sequence)
            return
        frame = parse_line(data, maximum_bytes)
        message = frame.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if (
            sequence != 1
            or not self._initialized
            or frame.keys() != {"type", "session_id", "parent_tool_use_id", "message"}
            or frame["type"] != "user"
            or frame["session_id"] != self._session_id
            or frame["parent_tool_use_id"] is not None
            or not isinstance(message, dict)
            or message.keys() != {"role", "content"}
            or message["role"] != "user"
            or not isinstance(content, list)
            or len(content) != 1
            or not isinstance(content[0], dict)
            or content[0].keys() != {"type", "text"}
            or content[0]["type"] != "text"
            or not isinstance(content[0]["text"], str)
            or not content[0]["text"].strip()
        ):
            raise PolicyDeniedError("frame is outside the managed Claude text turn")
        self._prompt_received = True

    def admit_output(self, frame: dict, data: bytes) -> str:
        if not self._initialized:
            response = claude_initialize_response(frame)
            self._initialized = True
            return response
        kind = frame.get("type")
        system_notice = frame.get("subtype") == "init" or (
            frame.get("subtype") == "status" and frame.get("status") == "requesting"
        )
        if (
            not self._prompt_received
            or self._result_received
            or frame.get("session_id") != self._session_id
            or kind not in ("system", "assistant", "stream_event", "result")
            or (kind == "system" and not system_notice)
        ):
            raise InvalidRequestError("frame is outside the managed Claude text turn")
        if kind == "result":
            self._result_received = True
        return data.decode()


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
