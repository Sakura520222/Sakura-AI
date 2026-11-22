"""Daemon-side admission of one managed Codex workspace turn."""

from pathlib import PurePosixPath

from .codex_approvals import (
    CODEX_WORKSPACE_ENVIRONMENT_ID,
    CODEX_WORKSPACE_EXEC_URL,
    CodexApprovalMode,
    CodexWorkspacePolicy,
)
from .errors import PolicyDeniedError
from .managed_protocol import _identifier, _is_denial, parse_line

_FILE_APPROVAL = "item/fileChange/requestApproval"
_COMMAND_APPROVAL = "item/commandExecution/requestApproval"
_DECISIONS = frozenset({"accept", "decline", "cancel"})
_INITIALIZE = {
    "clientInfo": {"name": "sakura_ai", "title": "Sakura AI", "version": "0.1"},
    "capabilities": {"experimentalApi": True},
}


def _single_text_input(value: object) -> bool:
    return (
        isinstance(value, list)
        and len(value) == 1
        and isinstance(value[0], dict)
        and value[0].keys() == {"type", "text"}
        and value[0]["type"] == "text"
        and isinstance(value[0]["text"], str)
    )


class MeteredCodexWorkspaceFrames:
    def __init__(
        self, model_id: str, mode: CodexApprovalMode, *, isolated_executor: bool = False
    ):
        self._model_id = model_id
        self._policy = CodexWorkspacePolicy(mode, isolated_executor)
        self._environment_requested = False
        self._environment_ready = not isolated_executor
        self._pending: tuple[int, str] | None = None
        self._pending_steer: int | None = None
        self._initialized = False
        self._ready = False
        self._thread_id: str | None = None
        self._turn_id: str | None = None
        self._turn_started = False
        self._turn_finished = False
        self._interrupted = False
        self._approvals: dict[int | str, frozenset[str]] = {}
        self._used_approvals: set[int | str] = set()
        self._running_commands: set[str] = set()

    @property
    def waiting_for_user(self) -> bool:
        return bool(self._approvals)

    @property
    def working_in_executor(self) -> bool:
        return bool(self._running_commands)

    @property
    def opening_thread(self) -> bool:
        return self._thread_id is None

    def admit_input(self, line: bytes, maximum_bytes: int) -> int | None:
        frame = parse_line(line, maximum_bytes)
        method, params = frame.get("method"), frame.get("params")
        if method is None:
            reply = frame.get("result")
            request_id = frame.get("id")
            if type(request_id) in (int, str) and request_id in self._approvals:
                if (
                    frame.keys() != {"id", "result"}
                    or not isinstance(reply, dict)
                    or reply.keys() != {"decision"}
                    or not isinstance(reply["decision"], str)
                    or reply["decision"] not in self._approvals[request_id]
                    or self._turn_finished
                    or self._interrupted
                ):
                    raise PolicyDeniedError("workspace approval reply is not admitted")
                self._approvals.pop(request_id)
                return
            if _is_denial(frame):
                return
            raise PolicyDeniedError("workspace reply has no current approval")
        if (
            method == "initialized"
            and frame == {"method": method, "params": {}}
            and self._initialized
            and not self._ready
        ):
            self._ready = True
            return
        if (
            frame.keys() != {"method", "id", "params"}
            or type(frame["id"]) is not int
            or not 0 < frame["id"] < 2**53
            or not isinstance(params, dict)
            or self._pending is not None
            or frame["id"] == self._pending_steer
        ):
            raise PolicyDeniedError("workspace request is outside its sequence")
        if method == "initialize":
            allowed = not self._initialized and params == _INITIALIZE
        elif method == "environment/add":
            allowed = (
                self._policy.isolated_executor
                and self._ready
                and not self._environment_requested
                and params
                == {
                    "environmentId": CODEX_WORKSPACE_ENVIRONMENT_ID,
                    "execServerUrl": CODEX_WORKSPACE_EXEC_URL,
                }
            )
            if allowed:
                self._environment_requested = True
        elif method == "thread/start":
            allowed = (
                self._ready
                and self._environment_ready
                and self._thread_id is None
                and params
                == {
                    **self._policy.thread_fields(),
                    "model": self._model_id,
                    "ephemeral": True,
                }
            )
        elif method == "turn/start":
            inputs = params.get("input")
            policy = self._policy.turn_fields()
            allowed = (
                self._thread_id is not None
                and not self._turn_started
                and params.keys() == {"threadId", "input", *policy}
                and params["threadId"] == self._thread_id
                and all(params[key] == value for key, value in policy.items())
                and _single_text_input(inputs)
            )
            if allowed:
                self._turn_started = True
        elif method == "turn/steer":
            if (
                self._pending_steer is not None
                or self._turn_id is None
                or self._interrupted
                or self._turn_finished
                or params.keys()
                != {"threadId", "expectedTurnId", "input", "clientUserMessageId"}
                or params["threadId"] != self._thread_id
                or params["expectedTurnId"] != self._turn_id
                or not _identifier(params["clientUserMessageId"])
                or not _single_text_input(params["input"])
            ):
                raise PolicyDeniedError(
                    "workspace guidance does not match the active turn"
                )
            self._pending_steer = frame["id"]
            return self._pending_steer
        elif method == "turn/interrupt":
            allowed = (
                self._turn_id is not None
                and not self._interrupted
                and not self._turn_finished
                and params == {"threadId": self._thread_id, "turnId": self._turn_id}
            )
            if allowed:
                self._interrupted = True
                self._approvals.clear()
        else:
            allowed = False
        if not allowed:
            raise PolicyDeniedError(
                "workspace request does not match the enrolled profile"
            )
        self._pending = (frame["id"], method)

    def observe(self, frame: dict) -> None:
        method, ident = frame.get("method"), frame.get("id")
        if method is None and type(ident) is int and ident == self._pending_steer:
            self._pending_steer = None
            result = frame.get("result")
            if "error" not in frame and (
                not isinstance(result, dict) or result.get("turnId") != self._turn_id
            ):
                raise PolicyDeniedError(
                    "workspace guidance acknowledgement changed turn"
                )
            return
        if (
            method is None
            and self._pending is not None
            and type(ident) is int
            and ident == self._pending[0]
        ):
            _, pending = self._pending
            self._pending = None
            result = frame.get("result")
            if not isinstance(result, dict):
                return
            if pending == "initialize":
                self._initialized = True
            elif pending == "environment/add":
                if result:
                    raise PolicyDeniedError(
                        "workspace execution environment acknowledgement is invalid"
                    )
                self._environment_ready = True
            elif pending in ("thread/start", "turn/start"):
                key = "thread" if pending == "thread/start" else "turn"
                entry = result.get(key)
                identifier = entry.get("id") if isinstance(entry, dict) else None
                if not _identifier(identifier):
                    raise PolicyDeniedError("workspace native identity is invalid")
                if key == "thread":
                    self._thread_id = identifier
                elif self._turn_id not in (None, identifier):
                    raise PolicyDeniedError("workspace turn identity changed")
                else:
                    self._turn_id = identifier
            return
        params = frame.get("params")
        if not isinstance(params, dict) or params.get("threadId") != self._thread_id:
            return
        if method == "turn/completed":
            turn = params.get("turn")
            if isinstance(turn, dict) and turn.get("id") == self._turn_id:
                self._turn_finished = True
                self._approvals.clear()
                self._running_commands.clear()
        elif method in {"item/started", "item/completed"}:
            item = params.get("item")
            if isinstance(item, dict) and item.get("type") == "commandExecution":
                if not self._policy.isolated_executor:
                    raise PolicyDeniedError(
                        "workspace command has no admitted executor"
                    )
                item_id, turn_id = item.get("id"), params.get("turnId")
                if (
                    not self._turn_started
                    or self._turn_finished
                    or not _identifier(item_id)
                    or not _identifier(turn_id)
                    or self._turn_id not in (None, turn_id)
                ):
                    raise PolicyDeniedError(
                        "workspace command is outside the active turn"
                    )
                self._turn_id = turn_id
                if method == "item/started":
                    self._running_commands.add(item_id)
                else:
                    self._running_commands.discard(item_id)
        elif method == "serverRequest/resolved":
            resolved = params.get("requestId")
            if type(resolved) in (int, str):
                self._approvals.pop(resolved, None)
        elif self._policy.mode == CodexApprovalMode.ASK and (
            method == _FILE_APPROVAL
            or (method == _COMMAND_APPROVAL and self._policy.isolated_executor)
        ):
            self._observe_approval(ident, params, command=method == _COMMAND_APPROVAL)

    def _observe_approval(self, ident: object, params: dict, *, command: bool) -> None:
        turn_id = params.get("turnId")
        if (
            type(ident) not in (int, str)
            or ident in self._used_approvals
            or not self._turn_started
            or self._turn_finished
            or self._interrupted
            or not _identifier(turn_id)
            or self._turn_id not in (None, turn_id)
            or not _identifier(params.get("itemId"))
        ):
            raise PolicyDeniedError("workspace approval does not match the active turn")
        root = params.get("cwd" if command else "grantRoot")
        if (root is not None or command) and (
            not isinstance(root, str)
            or not PurePosixPath(root).is_relative_to("/workspace")
            or ".." in PurePosixPath(root).parts
        ):
            raise PolicyDeniedError("workspace approval grant is outside the workspace")
        if command and (
            params.get("environmentId") not in (None, CODEX_WORKSPACE_ENVIRONMENT_ID)
            or params.get("kind", "command") != "command"
            or params.get("networkApprovalContext") is not None
            or params.get("proposedNetworkPolicyAmendments")
            or params.get("additionalPermissions") is not None
        ):
            raise PolicyDeniedError(
                "workspace command approval changed execution authority"
            )
        offered = params.get("availableDecisions")
        if offered is not None and not isinstance(offered, list):
            raise PolicyDeniedError("workspace approval choices are invalid")
        decisions = (
            _DECISIONS
            if offered is None
            else _DECISIONS.intersection(
                value for value in offered if isinstance(value, str)
            )
        )
        if not decisions:
            raise PolicyDeniedError("workspace approval has no one-time decision")
        self._turn_id = turn_id
        self._used_approvals.add(ident)
        self._approvals[ident] = decisions
