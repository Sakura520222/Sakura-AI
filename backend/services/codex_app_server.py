"""Fixture-testable Codex app-server client. No process, credential or routing admission."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol

from jsonschema import Draft202012Validator
from referencing import Registry

from backend.services.codex_workspace_approval import (
    WORKSPACE_APPROVAL_METHODS,
    WORKSPACE_ITEM_TYPES,
    CodexApprovalDecision,
    CodexWorkspaceApproval,
    CodexWorkspaceApprovals,
    CodexWorkspaceReceipt,
    InvalidWorkspaceApproval,
)
from sandboxer.src.sakura_ai_sandboxer.codex_approvals import (
    CODEX_WORKSPACE_ENVIRONMENT_ID,
    CODEX_WORKSPACE_EXEC_URL,
    NATIVE_APPROVAL_PARAMETERS,
    PROTECTED_TEXT_APPROVALS,
    CodexApprovalMode,
    CodexWorkspacePolicy,
)

_MAX_LINE_BYTES = 1024 * 1024
_MAX_EARLY_EVENTS = 64
_IDENTIFIER = re.compile(r"[A-Za-z0-9_.-]{1,128}")
_TURN_EVENTS = {
    "item/agentMessage/delta",
    "item/started",
    "item/completed",
    "thread/tokenUsage/updated",
    "turn/completed",
}
_TEXT_ITEMS = {"userMessage", "agentMessage", "reasoning", "plan", "contextCompaction"}
_TOOL_REQUEST = "item/tool/call"
_TOOL_ITEM = "dynamicToolCall"
_TOOL_VERSION = re.compile(r"(?<![0-9])0\.170\.0(?![0-9])")
WorkspaceApprovalHandler = Callable[
    [CodexWorkspaceApproval], Awaitable[CodexApprovalDecision]
]


class CodexAppServerTransport(Protocol):
    """A trusted owner provides sandboxed, bounded bidirectional JSONL I/O."""

    async def send_line(self, data: bytes) -> None: ...

    async def receive_line(self, maximum_bytes: int) -> bytes: ...

    async def aclose(self) -> None: ...


class CodexProtocolError(RuntimeError):
    """Fixed diagnostics only. Server frames and error bodies remain private."""


class _State(StrEnum):
    NEW = "new"
    INITIALIZING = "initializing"
    INITIALIZED = "initialized"
    OPENING = "opening"
    IDLE = "idle"
    STARTING = "starting"
    ACTIVE = "active"
    FINISHED = "finished"
    UNCERTAIN = "uncertain"
    CLOSED = "closed"


@dataclass(frozen=True)
class CodexTurnResult:
    thread_id: str
    turn_id: str
    status: str
    usage_event_observed: bool


@dataclass(frozen=True)
class CodexReadOnlyTool:
    """One definition selected by a trusted, already authorized host lane."""

    name: str
    description: str
    input_schema: dict[str, Any]


@dataclass(frozen=True)
class CodexReadOnlyCall:
    thread_id: str
    turn_id: str
    call_id: str
    tool: str
    arguments: dict[str, Any] = field(repr=False)


@dataclass(frozen=True)
class _ToolDefinition:
    wire: dict
    validator: Draft202012Validator

    @classmethod
    def prepare(cls, tool: CodexReadOnlyTool) -> _ToolDefinition:
        if (
            not isinstance(tool, CodexReadOnlyTool)
            or not isinstance(tool.description, str)
            or not tool.description.strip()
        ):
            raise CodexProtocolError("Invalid authorized Codex tool definition")
        name = _identifier(tool.name)
        try:
            schema = json.loads(json.dumps(tool.input_schema, allow_nan=False))
            if (
                not isinstance(schema, dict)
                or schema.get("type") != "object"
                or schema.get("additionalProperties") is not False
            ):
                raise ValueError
            Draft202012Validator.check_schema(schema)
        except Exception:
            raise CodexProtocolError("Invalid authorized Codex tool schema") from None
        return cls(
            {
                "type": "function",
                "name": name,
                "description": tool.description,
                "inputSchema": schema,
            },
            Draft202012Validator(schema, registry=Registry()),
        )

    def identity(self, payload: dict, id_key: str) -> tuple[str, str]:
        if (
            payload.get("tool") != self.wire["name"]
            or payload.get("namespace") is not None
        ):
            raise CodexProtocolError("Unapproved native Codex tool")
        call_id = _identifier(payload.get(id_key))
        arguments = _mapping(payload.get("arguments"))
        try:
            canonical = json.dumps(
                arguments, sort_keys=True, separators=(",", ":"), allow_nan=False
            )
            valid = self.validator.is_valid(arguments)
        except Exception:
            raise CodexProtocolError("Invalid native Codex tool arguments") from None
        if not valid:
            raise CodexProtocolError("Invalid native Codex tool arguments")
        return call_id, canonical


@dataclass(repr=False)
class _ToolTurn:
    definition: _ToolDefinition
    execute: Callable[[CodexReadOnlyCall], Awaitable[str]]
    started: tuple[str, str] | None = None
    requested: tuple[str, str] | None = None
    rpc_id: int | str | None = None
    replied: bool = False
    finished: bool = False

    def request(self, frame: dict, thread_id: str, turn_id: str) -> None:
        params = _mapping(frame.get("params"))
        rpc_id = frame.get("id")
        if (
            self.requested is not None
            or frame.keys() != {"method", "id", "params"}
            or not (
                type(rpc_id) is int
                and 0 <= rpc_id < 2**53
                or isinstance(rpc_id, str)
                and _IDENTIFIER.fullmatch(rpc_id)
            )
            or params.keys()
            - {"threadId", "turnId", "callId", "tool", "arguments", "namespace"}
            or params.get("threadId") != thread_id
            or params.get("turnId") != turn_id
        ):
            raise CodexProtocolError("Unverified native Codex tool request")
        self.requested = self.definition.identity(params, "callId")
        self.rpc_id = rpc_id

    def observe(self, method: str, item: dict) -> None:
        identity = self.definition.identity(item, "id")
        if method == "item/started":
            if self.started is not None or item.get("status") != "inProgress":
                raise CodexProtocolError("Unverified native Codex tool start")
            self.started = identity
        else:
            succeeded = item.get("success")
            if (
                self.finished
                or not self.replied
                or identity != self.started
                or item.get("status") != "completed"
                or succeeded is not None
                and succeeded is not True
            ):
                raise CodexProtocolError("Unverified native Codex tool completion")
            self.finished = True


def codex_runtime_diagnostics() -> dict:
    """Describe task routing gates independently of the registered text transport."""
    return {
        "backend": "codex_cli",
        "state": "unavailable",
        "protocol": "jsonl",
        "routable": False,
        "approval_modes": {mode: False for mode in NATIVE_APPROVAL_PARAMETERS},
        "blockers": [
            "managed_task_factory_unavailable",
            "registered_workspace_tool_policy_unavailable",
            "metered_function_continuation_unavailable",
            "persistent_thread_recovery_unavailable",
        ],
    }


def _identifier(value) -> str:
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise CodexProtocolError("Invalid Codex identifier")
    return value


def _mapping(value) -> dict:
    if not isinstance(value, dict):
        raise CodexProtocolError("Invalid Codex message shape")
    return value


def _unique_keys(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON key")
    return result


class CodexAppServerSession:
    """Stream native turns through a transport admitted by the host."""

    def __init__(self, transport: CodexAppServerTransport):
        self._transport = transport
        self._write_lock = asyncio.Lock()
        self._state = _State.NEW
        self._next_id = 0
        self._thread_id: str | None = None
        self._turn_id: str | None = None
        self._interrupt_id: int | None = None
        self._interrupt_acknowledged = False
        self._approval_stopped = asyncio.Event()
        self._read_only_tool: _ToolDefinition | None = None
        self._workspace: CodexWorkspacePolicy | None = None
        self._workspace_finished = False
        self._approval_waiting = False
        self._steer_ack: tuple[int, asyncio.Future[bool]] | None = None
        self._steering_receipts: dict[int, asyncio.Future[bool]] = {}

    @property
    def workspace_turn_active(self) -> bool:
        return (
            self._workspace is not None
            and self._state is _State.ACTIVE
            and not self._workspace_finished
            and self._interrupt_id is None
        )

    @property
    def workspace_can_steer(self) -> bool:
        return (
            self.workspace_turn_active
            and not self._approval_waiting
            and self._steer_ack is None
        )

    def _resolve_steer(self, acknowledged: bool) -> None:
        pending, self._steer_ack = self._steer_ack, None
        if pending is not None and not pending[1].done():
            pending[1].set_result(acknowledged)

    async def confirm_stream_replacement(self, request_id: int) -> bool:
        receipt = self._steering_receipts.pop(request_id, None)
        return receipt is not None and await asyncio.shield(receipt)

    async def steer_workspace_turn(self, text: str, message_id: str) -> bool | None:
        """Return None when unsent, True for a matching native ACK, False otherwise."""
        if not isinstance(text, str) or not text.strip():
            raise ValueError("Codex guidance text is required")
        _identifier(message_id)
        if not self.workspace_can_steer:
            return None
        request_id = self._reserve_id()
        frame = {
            "id": request_id,
            "method": "turn/steer",
            "params": {
                "threadId": self._thread_id,
                "expectedTurnId": self._turn_id,
                "input": [{"type": "text", "text": text}],
                "clientUserMessageId": message_id,
            },
        }
        if len(self._encode_line(frame)) > _MAX_LINE_BYTES:
            return False
        ack = asyncio.get_running_loop().create_future()
        self._steer_ack = (request_id, ack)
        self._steering_receipts[request_id] = ack
        try:
            await self._send(frame, tool_reply=True)
        except BaseException:
            if self._steer_ack is not None and self._steer_ack[0] == request_id:
                self._resolve_steer(False)
            raise
        return await ack

    def _require(self, expected: _State) -> None:
        if self._state is not expected:
            raise CodexProtocolError("Codex session is not in the required state")

    def _mark_uncertain(self) -> None:
        if self._state is not _State.CLOSED:
            self._state = _State.UNCERTAIN

    def _reserve_id(self) -> int:
        self._next_id += 1
        return self._next_id

    @staticmethod
    def _encode_line(frame: dict) -> bytes:
        return json.dumps(frame, ensure_ascii=True, allow_nan=False).encode() + b"\n"

    async def _send(self, frame: dict, *, tool_reply: bool = False) -> None:
        try:
            line = self._encode_line(frame)
            if len(line) > _MAX_LINE_BYTES:
                raise CodexProtocolError("Codex request exceeds the line limit")
            async with self._write_lock:
                if tool_reply and (
                    self._state is not _State.ACTIVE or self._interrupt_id is not None
                ):
                    raise CodexProtocolError("Codex tool turn no longer owns its reply")
                await self._transport.send_line(line)
        except OSError, ValueError, TypeError:
            raise CodexProtocolError("Codex transport write failed") from None

    async def _receive(self) -> dict:
        try:
            line = await self._transport.receive_line(_MAX_LINE_BYTES)
            if not isinstance(line, bytes) or not line or not line.endswith(b"\n"):
                raise CodexProtocolError("Codex transport ended with unfinished work")
            if len(line) > _MAX_LINE_BYTES:
                raise CodexProtocolError("Codex response exceeds the line limit")
            frame = _mapping(
                json.loads(line.decode("utf-8"), object_pairs_hook=_unique_keys)
            )
        except OSError, ValueError, RecursionError:
            raise CodexProtocolError("Invalid Codex transport response") from None
        if frame.get("jsonrpc", "2.0") != "2.0":
            raise CodexProtocolError("Unsupported Codex RPC version")
        if "method" in frame and not isinstance(frame["method"], str):
            raise CodexProtocolError("Invalid Codex RPC method")
        return frame

    async def _decline(self, frame: dict) -> None:
        request_id = frame["id"]
        if type(request_id) not in (str, int):
            raise CodexProtocolError("Invalid Codex server request ID")
        method = frame["method"]
        if method in {
            "item/commandExecution/requestApproval",
            "item/fileChange/requestApproval",
        }:
            reply = {"result": {"decision": "decline"}}
        elif method == "item/permissions/requestApproval":
            reply = {"result": {"permissions": {}, "scope": "turn"}}
        else:
            reply = {"error": {"code": -32601, "message": "Server request declined"}}
        await self._send({"id": request_id, **reply})

    @staticmethod
    def _result(frame: dict, request_id: int) -> dict:
        if type(frame.get("id")) is not int or frame["id"] != request_id:
            raise CodexProtocolError("Unexpected Codex RPC response")
        if "error" in frame:
            raise CodexProtocolError("Codex rejected the RPC request")
        return _mapping(frame.get("result"))

    async def _request(
        self,
        method: str,
        params: dict,
        early: list[dict] | None = None,
        *,
        read_only_tool: bool = False,
        workspace: bool = False,
    ):
        request_id = self._reserve_id()
        await self._send({"id": request_id, "method": method, "params": params})
        while True:
            frame = await self._receive()
            if "method" not in frame:
                return self._result(frame, request_id)
            is_tool_request = read_only_tool and frame["method"] == _TOOL_REQUEST
            is_approval_request = (
                workspace and frame["method"] in WORKSPACE_APPROVAL_METHODS
            )
            if early is not None and (
                is_tool_request
                or is_approval_request
                or ("id" not in frame and frame["method"] in _TURN_EVENTS)
            ):
                if len(early) >= _MAX_EARLY_EVENTS:
                    raise CodexProtocolError(
                        "Too many Codex events before the turn acknowledgement"
                    )
                early.append(frame)
            elif "id" in frame:
                await self._decline(frame)

    async def initialize(self) -> None:
        await self._initialize(experimental_tools=False)

    async def _initialize(self, *, experimental_tools: bool) -> None:
        self._require(_State.NEW)
        self._state = _State.INITIALIZING
        try:
            result = await self._request(
                "initialize",
                {
                    "clientInfo": {
                        "name": "sakura_ai",
                        "title": "Sakura AI",
                        "version": "0.1",
                    },
                    **(
                        {"capabilities": {"experimentalApi": True}}
                        if experimental_tools
                        else {}
                    ),
                },
            )
            if experimental_tools:
                agent = result.get("userAgent")
                if not isinstance(agent, str) or not _TOOL_VERSION.search(agent):
                    raise CodexProtocolError(
                        "Codex tool protocol is not the pinned version"
                    )
            await self._send({"method": "initialized", "params": {}})
            self._require(_State.INITIALIZING)
        except BaseException:
            self._mark_uncertain()
            raise
        self._state = _State.INITIALIZED

    async def open_tool_thread(self, *, model: str, tool: CodexReadOnlyTool) -> str:
        """Open an ephemeral thread using a separately admitted read-only transport."""
        self._require(_State.NEW)
        model = _identifier(model)
        approved = _ToolDefinition.prepare(tool)
        await self._initialize(experimental_tools=True)
        thread = await self._open_thread(model=model, read_only_tool=approved)
        self._read_only_tool = approved
        return thread

    async def open_workspace_thread(
        self,
        *,
        model: str,
        approval_mode: CodexApprovalMode,
        isolated_executor: bool = False,
    ) -> str:
        """Open a native editing thread within an externally isolated workspace."""
        self._require(_State.NEW)
        if not isinstance(approval_mode, CodexApprovalMode):
            raise ValueError("A native workspace approval mode is required")
        workspace = CodexWorkspacePolicy(approval_mode, isolated_executor)
        await self._initialize(experimental_tools=True)
        if isolated_executor:
            try:
                result = await self._request(
                    "environment/add",
                    {
                        "environmentId": CODEX_WORKSPACE_ENVIRONMENT_ID,
                        "execServerUrl": CODEX_WORKSPACE_EXEC_URL,
                    },
                )
                if result:
                    raise CodexProtocolError(
                        "Invalid Codex execution environment acknowledgement"
                    )
            except BaseException:
                self._mark_uncertain()
                raise
        thread = await self._open_thread(model=model, workspace=workspace)
        self._workspace = workspace
        return thread

    async def open_thread(
        self,
        *,
        model: str | None = None,
        resume_thread_id: str | None = None,
        approval_mode: CodexApprovalMode | None = None,
    ) -> str:
        """Resume only an explicitly named, verified idle thread. Never replay its input."""
        self._require(_State.INITIALIZED)
        self._reject_tool_mode(approval_mode)
        return await self._open_thread(model=model, resume_thread_id=resume_thread_id)

    async def _open_thread(
        self,
        *,
        model: str | None,
        resume_thread_id: str | None = None,
        read_only_tool: _ToolDefinition | None = None,
        workspace: CodexWorkspacePolicy | None = None,
    ) -> str:
        self._require(_State.INITIALIZED)
        settings = (
            workspace.thread_fields()
            if workspace is not None
            else {
                "cwd": "/workspace",
                "sandbox": "read-only",
                **PROTECTED_TEXT_APPROVALS.rpc_fields(),
            }
        )
        if resume_thread_id is not None:
            _identifier(resume_thread_id)
            if model is not None:
                raise ValueError("Resuming requires the original Codex model")
            method = "thread/resume"
            settings.update(threadId=resume_thread_id, excludeTurns=True)
        else:
            method = "thread/start"
            settings.update(model=_identifier(model))
            if read_only_tool is not None:
                settings.update(ephemeral=True, dynamicTools=[read_only_tool.wire])
            elif workspace is not None:
                settings["ephemeral"] = True
        self._state = _State.OPENING
        try:
            result = await self._request(method, settings)
            if workspace is None:
                self._verify_protected_thread(result)
            else:
                sandbox = _mapping(result.get("sandbox"))
                approvals = NATIVE_APPROVAL_PARAMETERS[workspace.mode].rpc_fields()
                asks = workspace.mode == CodexApprovalMode.ASK
                sandbox_type = "readOnly" if asks else "workspaceWrite"
                if (
                    result.get("cwd") != "/workspace"
                    or result.get("model") != model
                    or sandbox.get("type") != sandbox_type
                    or sandbox.get("networkAccess", False if asks else None)
                    is not False
                    or any(result.get(key) != value for key, value in approvals.items())
                ):
                    raise CodexProtocolError(
                        "Codex did not confirm the native workspace policy"
                    )
            thread = _mapping(result.get("thread"))
            thread_id = _identifier(thread.get("id"))
            if (read_only_tool is not None or workspace is not None) and thread.get(
                "ephemeral"
            ) is not True:
                raise CodexProtocolError(
                    "Codex did not confirm an ephemeral tool thread"
                )
            if resume_thread_id is not None and (
                thread_id != resume_thread_id
                or _mapping(thread.get("status")).get("type") != "idle"
            ):
                raise CodexProtocolError(
                    "Codex thread recovery requires a verified idle session"
                )
            self._require(_State.OPENING)
        except BaseException:
            self._mark_uncertain()
            raise
        self._thread_id = thread_id
        self._state = _State.IDLE
        return thread_id

    @staticmethod
    def _reject_tool_mode(approval_mode: CodexApprovalMode | None) -> None:
        if approval_mode is not None:
            raise CodexProtocolError("Native Codex tool approval modes are unavailable")

    @staticmethod
    def _verify_protected_thread(result: dict) -> None:
        sandbox = result.get("sandbox")
        if (
            any(
                result.get(key) != value
                for key, value in PROTECTED_TEXT_APPROVALS.rpc_fields().items()
            )
            or not isinstance(sandbox, dict)
            or sandbox.get("type") != "readOnly"
            or sandbox.get("networkAccess", False) is not False
        ):
            raise CodexProtocolError(
                "Codex did not confirm the protected thread policy"
            )

    async def run_turn(
        self,
        text: str,
        *,
        on_delta: Callable[[str], Awaitable[None]] | None = None,
        approval_mode: CodexApprovalMode | None = None,
    ) -> CodexTurnResult:
        self._require(_State.IDLE)
        self._reject_tool_mode(approval_mode)
        if self._read_only_tool is not None:
            raise CodexProtocolError("Codex text turn requires a text-only thread")
        if self._workspace is not None:
            raise CodexProtocolError("Use the workspace turn interface for this thread")
        return await self._run_turn(text, on_delta=on_delta)

    async def run_tool_turn(
        self,
        text: str,
        *,
        execute: Callable[[CodexReadOnlyCall], Awaitable[str]],
        on_delta: Callable[[str], Awaitable[None]] | None = None,
    ) -> CodexTurnResult:
        """Execute one authorized read and verify its native lifecycle and terminal result."""
        self._require(_State.IDLE)
        if self._read_only_tool is None or not callable(execute):
            raise CodexProtocolError("Codex read-only tool lane is unavailable")
        return await self._run_turn(
            text, on_delta=on_delta, tool=_ToolTurn(self._read_only_tool, execute)
        )

    async def run_workspace_turn(
        self,
        text: str,
        *,
        on_approval: WorkspaceApprovalHandler | None = None,
        on_started: Callable[[str, str], Awaitable[None]] | None = None,
        on_effect: Callable[[CodexWorkspaceReceipt], Awaitable[None]] | None = None,
        on_delta: Callable[[str], Awaitable[None]] | None = None,
    ) -> CodexTurnResult:
        self._require(_State.IDLE)
        if self._workspace is None:
            raise CodexProtocolError("Native Codex workspace turn is unavailable")
        if (self._workspace.mode == CodexApprovalMode.ASK) != (on_approval is not None):
            raise CodexProtocolError(
                "Native workspace approval handler does not match the mode"
            )
        return await self._run_turn(
            text,
            on_delta=on_delta,
            on_approval=on_approval,
            on_started=on_started,
            on_effect=on_effect,
        )

    async def _run_turn(
        self,
        text: str,
        *,
        on_delta: Callable[[str], Awaitable[None]] | None,
        tool: _ToolTurn | None = None,
        on_approval: WorkspaceApprovalHandler | None = None,
        on_started: Callable[[str, str], Awaitable[None]] | None = None,
        on_effect: Callable[[CodexWorkspaceReceipt], Awaitable[None]] | None = None,
    ) -> CodexTurnResult:
        if not isinstance(text, str) or not text.strip():
            raise ValueError("Codex turn text is required")
        self._state = _State.STARTING
        early: list[dict] = []
        policy = (
            self._workspace.turn_fields()
            if self._workspace is not None
            else {
                **PROTECTED_TEXT_APPROVALS.rpc_fields(),
                "sandboxPolicy": {"type": "readOnly", "networkAccess": False},
            }
        )
        try:
            result = await self._request(
                "turn/start",
                {
                    "threadId": self._thread_id,
                    "input": [{"type": "text", "text": text}],
                    **policy,
                },
                early,
                read_only_tool=tool is not None,
                workspace=self._workspace is not None,
            )
            turn = _mapping(result.get("turn"))
            self._require(_State.STARTING)
            self._turn_id = _identifier(turn.get("id"))
            self._state = _State.ACTIVE
            if on_started is not None:
                await on_started(self._thread_id, self._turn_id)
            turn_result = await self._read_turn(
                early, on_delta, tool, on_approval=on_approval, on_effect=on_effect
            )
            self._require(_State.ACTIVE)
        except BaseException:
            self._mark_uncertain()
            raise
        finally:
            self._workspace_finished = True
            self._resolve_steer(False)
        self._turn_id = None
        self._interrupt_id = None
        self._interrupt_acknowledged = False
        self._state = (
            _State.IDLE if tool is None and self._workspace is None else _State.FINISHED
        )
        return turn_result

    async def _answer_tool(self, tool: _ToolTurn) -> None:
        if tool.started is None or tool.requested is None or tool.replied:
            return
        if tool.started != tool.requested or self._interrupt_id is not None:
            raise CodexProtocolError("Native Codex tool is outside its admitted call")
        call_id, arguments = tool.requested
        call = CodexReadOnlyCall(
            self._thread_id,
            self._turn_id,
            call_id,
            tool.definition.wire["name"],
            json.loads(arguments),
        )
        try:
            text = await tool.execute(call)
        except Exception:
            raise CodexProtocolError("Authorized Codex read did not complete") from None
        if not isinstance(text, str) or not text.strip():
            raise CodexProtocolError("Invalid authorized Codex tool result")
        tool.replied = True
        await self._send(
            {
                "id": tool.rpc_id,
                "result": {
                    "success": True,
                    "contentItems": [{"type": "inputText", "text": text}],
                },
            },
            tool_reply=True,
        )

    async def _answer_workspace_approval(
        self,
        request: CodexWorkspaceApproval,
        decide: WorkspaceApprovalHandler,
    ) -> None:
        async def answer():
            return await decide(request)

        approval = asyncio.create_task(answer())
        stopped = asyncio.create_task(self._approval_stopped.wait())
        try:
            await asyncio.wait((approval, stopped), return_when=asyncio.FIRST_COMPLETED)
            if self._approval_stopped.is_set():
                return
            decision = await approval
            if (
                not isinstance(decision, CodexApprovalDecision)
                or decision not in request.decisions
            ):
                raise CodexProtocolError("Native approval decision is not allowed")
            await self._send(
                {"id": request.request_id, "result": {"decision": decision.value}},
                tool_reply=True,
            )
        finally:
            for task in (approval, stopped):
                if not task.done():
                    task.cancel()
            await asyncio.gather(approval, stopped, return_exceptions=True)

    async def _read_turn(
        self,
        early,
        on_delta,
        tool: _ToolTurn | None = None,
        *,
        on_approval: WorkspaceApprovalHandler | None = None,
        on_effect: Callable[[CodexWorkspaceReceipt], Awaitable[None]] | None = None,
    ) -> CodexTurnResult:
        buffered = iter(early)
        status = None
        usage_observed = False
        workspace = (
            CodexWorkspaceApprovals(
                self._thread_id,
                self._turn_id,
                environment_id=CODEX_WORKSPACE_ENVIRONMENT_ID
                if self._workspace.isolated_executor
                else None,
            )
            if self._workspace is not None
            else None
        )
        while status is None or (
            self._interrupt_id is not None and not self._interrupt_acknowledged
        ):
            frame = next(buffered, None)
            if frame is None:
                frame = await self._receive()
            method = frame.get("method")
            if (
                workspace is not None
                and on_approval is not None
                and method in WORKSPACE_APPROVAL_METHODS
                and not self._approval_stopped.is_set()
            ):
                if status is not None:
                    raise CodexProtocolError(
                        "Workspace approval followed the terminal turn"
                    )
                if frame.keys() - {"jsonrpc", "id", "method", "params"}:
                    raise CodexProtocolError("Invalid native approval request frame")
                try:
                    request = workspace.request(
                        method, frame.get("id"), _mapping(frame.get("params"))
                    )
                except InvalidWorkspaceApproval as exc:
                    raise CodexProtocolError(str(exc)) from None
                self._approval_waiting = True
                try:
                    await self._answer_workspace_approval(request, on_approval)
                finally:
                    self._approval_waiting = False
                continue
            if tool is not None and method == _TOOL_REQUEST:
                if status is not None:
                    raise CodexProtocolError(
                        "Native Codex tool request followed the terminal turn"
                    )
                tool.request(frame, self._thread_id, self._turn_id)
                await self._answer_tool(tool)
                continue
            if "id" in frame:
                if method is not None:
                    await self._decline(frame)
                elif (
                    self._steer_ack is not None
                    and type(frame.get("id")) is int
                    and frame["id"] == self._steer_ack[0]
                ):
                    if "error" in frame:
                        self._resolve_steer(False)
                    elif (
                        self._result(frame, self._steer_ack[0]).get("turnId")
                        == self._turn_id
                    ):
                        self._resolve_steer(True)
                    else:
                        raise CodexProtocolError(
                            "Codex acknowledged guidance for another turn"
                        )
                elif (
                    self._interrupt_id is not None and not self._interrupt_acknowledged
                ):
                    self._result(frame, self._interrupt_id)
                    self._interrupt_acknowledged = True
                else:
                    raise CodexProtocolError(
                        "Unexpected Codex RPC response during a turn"
                    )
                continue
            if method not in _TURN_EVENTS:
                continue
            params = _mapping(frame.get("params"))
            if workspace is not None and method in {"item/started", "item/completed"}:
                item = _mapping(params.get("item"))
                if item.get("type") in WORKSPACE_ITEM_TYPES:
                    if status is not None:
                        raise CodexProtocolError(
                            "Workspace effect followed the terminal turn"
                        )
                    try:
                        receipt = workspace.observe(method, params, item)
                    except InvalidWorkspaceApproval as exc:
                        raise CodexProtocolError(str(exc)) from None
                    if receipt is not None and on_effect is not None:
                        await on_effect(receipt)
                    continue
            if tool is not None and method in {"item/started", "item/completed"}:
                item = _mapping(params.get("item"))
                if item.get("type") == _TOOL_ITEM:
                    if (
                        status is not None
                        or params.get("threadId") != self._thread_id
                        or params.get("turnId") != self._turn_id
                    ):
                        raise CodexProtocolError(
                            "Native Codex tool event is outside the active turn"
                        )
                    tool.observe(method, item)
                    await self._answer_tool(tool)
                    continue
            if _identifier(params.get("threadId")) != self._thread_id:
                continue
            if method == "turn/completed":
                turn = _mapping(params.get("turn"))
                if _identifier(turn.get("id")) == self._turn_id:
                    terminal = turn.get("status")
                    if terminal not in ("completed", "interrupted", "failed"):
                        raise CodexProtocolError("Invalid Codex terminal status")
                    if status is not None and terminal != status:
                        raise CodexProtocolError(
                            "Codex sent conflicting terminal statuses"
                        )
                    status = terminal
                    self._workspace_finished = True
                continue
            if _identifier(params.get("turnId")) != self._turn_id:
                continue
            if method == "thread/tokenUsage/updated":
                usage = params.get("tokenUsage")
                usage_observed |= isinstance(usage, dict) and bool(usage)
            elif (
                method == "item/agentMessage/delta"
                and on_delta is not None
                and status is None
            ):
                delta = params.get("delta")
                if not isinstance(delta, str):
                    raise CodexProtocolError("Invalid Codex text delta")
                await on_delta(delta)
            elif method in {"item/started", "item/completed"}:
                if _mapping(params.get("item")).get("type") not in _TEXT_ITEMS:
                    raise CodexProtocolError("Unverified native Codex tool event")
        if tool is not None and status == "completed" and not tool.finished:
            raise CodexProtocolError("Native Codex turn lacks verified tool completion")
        if (
            workspace is not None
            and status == "completed"
            and workspace.has_unfinished_effects
        ):
            raise CodexProtocolError(
                "Native Codex turn lacks workspace effect completion"
            )
        return CodexTurnResult(self._thread_id, self._turn_id, status, usage_observed)

    async def interrupt(self) -> bool:
        """Send one scoped interrupt; the turn reader observes acknowledgement and status."""
        if self._state is not _State.ACTIVE:
            return False
        if self._interrupt_id is None:
            self._interrupt_id = self._reserve_id()
            self._approval_stopped.set()
            try:
                await self._send(
                    {
                        "id": self._interrupt_id,
                        "method": "turn/interrupt",
                        "params": {
                            "threadId": self._thread_id,
                            "turnId": self._turn_id,
                        },
                    }
                )
            except BaseException:
                self._mark_uncertain()
                raise
        return True

    async def aclose(self) -> None:
        if self._state is not _State.CLOSED:
            self._state = _State.CLOSED
            self._approval_stopped.set()
            self._resolve_steer(False)
            await self._transport.aclose()
