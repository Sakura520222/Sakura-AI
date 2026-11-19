"""Fixture-testable Codex app-server client. No process, credential or routing admission."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

from sandboxer.src.sakura_ai_sandboxer.codex_approvals import (
    NATIVE_APPROVAL_PARAMETERS,
    PROTECTED_TEXT_APPROVALS,
    CodexApprovalMode,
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
    UNCERTAIN = "uncertain"
    CLOSED = "closed"


@dataclass(frozen=True)
class CodexTurnResult:
    thread_id: str
    turn_id: str
    status: str
    usage_event_observed: bool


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
    """Read one thread/turn per channel and decline native privilege requests."""

    def __init__(self, transport: CodexAppServerTransport):
        self._transport = transport
        self._write_lock = asyncio.Lock()
        self._state = _State.NEW
        self._next_id = 0
        self._thread_id: str | None = None
        self._turn_id: str | None = None
        self._interrupt_id: int | None = None
        self._interrupt_acknowledged = False

    def _require(self, expected: _State) -> None:
        if self._state is not expected:
            raise CodexProtocolError("Codex session is not in the required state")

    def _mark_uncertain(self) -> None:
        if self._state is not _State.CLOSED:
            self._state = _State.UNCERTAIN

    def _reserve_id(self) -> int:
        self._next_id += 1
        return self._next_id

    async def _send(self, frame: dict) -> None:
        try:
            line = (
                json.dumps(frame, ensure_ascii=True, allow_nan=False).encode() + b"\n"
            )
            if len(line) > _MAX_LINE_BYTES:
                raise CodexProtocolError("Codex request exceeds the line limit")
            async with self._write_lock:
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
        self, method: str, params: dict, early: list[dict] | None = None
    ):
        request_id = self._reserve_id()
        await self._send({"id": request_id, "method": method, "params": params})
        while True:
            frame = await self._receive()
            if "method" not in frame:
                return self._result(frame, request_id)
            if "id" in frame:
                await self._decline(frame)
            elif early is not None and frame["method"] in _TURN_EVENTS:
                if len(early) >= _MAX_EARLY_EVENTS:
                    raise CodexProtocolError(
                        "Too many Codex events before the turn acknowledgement"
                    )
                early.append(frame)

    async def initialize(self) -> None:
        self._require(_State.NEW)
        self._state = _State.INITIALIZING
        try:
            await self._request(
                "initialize",
                {
                    "clientInfo": {
                        "name": "sakura_ai",
                        "title": "Sakura AI",
                        "version": "0.1",
                    },
                },
            )
            await self._send({"method": "initialized", "params": {}})
            self._require(_State.INITIALIZING)
        except BaseException:
            self._mark_uncertain()
            raise
        self._state = _State.INITIALIZED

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
        settings = {
            "cwd": "/workspace",
            "sandbox": "read-only",
            **PROTECTED_TEXT_APPROVALS.rpc_fields(),
        }
        if resume_thread_id is not None:
            _identifier(resume_thread_id)
            if model is not None:
                raise ValueError("Resuming requires the original Codex model")
            method = "thread/resume"
            settings.update(threadId=resume_thread_id, excludeTurns=True)
        else:
            method = "thread/start"
            settings.update(model=_identifier(model))
        self._state = _State.OPENING
        try:
            result = await self._request(method, settings)
            self._verify_protected_thread(result)
            thread = _mapping(result.get("thread"))
            thread_id = _identifier(thread.get("id"))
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
        if not isinstance(text, str) or not text.strip():
            raise ValueError("Codex turn text is required")
        self._state = _State.STARTING
        early: list[dict] = []
        try:
            result = await self._request(
                "turn/start",
                {
                    "threadId": self._thread_id,
                    "input": [{"type": "text", "text": text}],
                    **PROTECTED_TEXT_APPROVALS.rpc_fields(),
                    # The pinned v0.170.0 server rejects readOnly.access.
                    # Docker still pins the only workspace and provides no network.
                    "sandboxPolicy": {"type": "readOnly", "networkAccess": False},
                },
                early,
            )
            turn = _mapping(result.get("turn"))
            self._require(_State.STARTING)
            self._turn_id = _identifier(turn.get("id"))
            self._state = _State.ACTIVE
            turn_result = await self._read_turn(early, on_delta)
            self._require(_State.ACTIVE)
        except BaseException:
            self._mark_uncertain()
            raise
        self._turn_id = None
        self._interrupt_id = None
        self._interrupt_acknowledged = False
        self._state = _State.IDLE
        return turn_result

    async def _read_turn(self, early, on_delta) -> CodexTurnResult:
        buffered = iter(early)
        status = None
        usage_observed = False
        while status is None or (
            self._interrupt_id is not None and not self._interrupt_acknowledged
        ):
            frame = next(buffered, None)
            if frame is None:
                frame = await self._receive()
            method = frame.get("method")
            if "id" in frame:
                if method is not None:
                    await self._decline(frame)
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
        return CodexTurnResult(self._thread_id, self._turn_id, status, usage_observed)

    async def interrupt(self) -> bool:
        """Send one scoped interrupt; the turn reader observes acknowledgement and status."""
        if self._state is not _State.ACTIVE:
            return False
        if self._interrupt_id is None:
            self._interrupt_id = self._reserve_id()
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
            await self._transport.aclose()
