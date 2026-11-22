"""Credential-free Pi orchestration over the metered platform model and tool APIs."""

from __future__ import annotations

import asyncio
import inspect
import json
import shutil
from collections.abc import Awaitable, Callable, Sequence
from copy import deepcopy
from dataclasses import dataclass
from typing import Any, Protocol

from backend.services.agent_team.execution import PI_RUNTIME_ROOT, start_pi_orchestrator

Message = dict[str, Any]
ToolDefinition = dict[str, Any]
EventSink = Callable[[dict[str, Any]], Awaitable[None] | None]

_MAX_FRAME_BYTES = 8 * 1024 * 1024
_PI_VERSION = "1.5.2"
_PI_PROTOCOL = 1
TRUNCATED_STOP_REASONS = frozenset({"length", "max_tokens", "context_overflow"})


class PlatformRuntimeError(RuntimeError):
    """A fixed, safe diagnostic for a bridge or protocol failure."""


class PlatformRuntimeUnavailable(PlatformRuntimeError):
    """The installed role cannot start the native runtime."""


@dataclass(frozen=True)
class RuntimeReply:
    message: Message
    stop_reason: str | None = None
    continue_with: Message | None = None


@dataclass(frozen=True)
class RuntimeToolReply:
    message: Message
    is_error: bool = False
    terminate: bool = False


ToolBatch = Callable[[list[Message]], Awaitable[list[RuntimeToolReply]]]
ParallelTool = Callable[[str], bool]
ToolPermission = Callable[[Message], Awaitable[bool | str]]


@dataclass(frozen=True)
class RuntimeResult:
    messages: list[Message]
    finish_reason: str
    backend: str = "pi"
    version: str = _PI_VERSION


class PlatformRuntime(Protocol):
    def available(self) -> bool: ...

    def descriptor(self) -> dict[str, Any]: ...

    async def probe(self) -> dict[str, Any]: ...

    async def run(
        self,
        *,
        messages: Sequence[Message],
        tools: Sequence[ToolDefinition],
        invoke_model: Callable[
            [list[Message], list[ToolDefinition]], Awaitable[Message | RuntimeReply]
        ],
        invoke_tool: Callable[[Message], Awaitable[Message | RuntimeToolReply]],
        before_model: Callable[[], Awaitable[Message | None]] | None = None,
        before_tool: ToolPermission | None = None,
        max_turns: int | None = None,
        on_event: EventSink | None = None,
        refresh_tools: Callable[[], Awaitable[list[ToolDefinition]]] | None = None,
        cancel_event: asyncio.Event | None = None,
        invoke_tool_batch: ToolBatch | None = None,
        parallel_tool: ParallelTool | None = None,
    ) -> RuntimeResult: ...


async def _emit(sink: EventSink | None, event: dict[str, Any]) -> None:
    if sink is not None:
        result = sink(event)
        if inspect.isawaitable(result):
            await result


async def _read_frame(reader: asyncio.StreamReader) -> dict[str, Any]:
    try:
        line = await reader.readline()
        frame = json.loads(line) if line else None
    except ValueError:
        raise PlatformRuntimeError("Invalid Pi bridge frame") from None
    if not isinstance(frame, dict) or not isinstance(frame.get("type"), str):
        raise PlatformRuntimeError("Pi bridge closed unexpectedly")
    return frame


async def _write_frame(writer: asyncio.StreamWriter, frame: dict[str, Any]) -> None:
    data = json.dumps(frame, ensure_ascii=False, allow_nan=False).encode("utf-8")
    if len(data) >= _MAX_FRAME_BYTES:
        raise PlatformRuntimeError("Pi bridge frame exceeds the size limit")
    writer.write(data + b"\n")
    try:
        await writer.drain()
    except BrokenPipeError, ConnectionResetError:
        raise PlatformRuntimeError("Pi bridge closed unexpectedly") from None


async def _verify_pi_greeting(reader: asyncio.StreamReader) -> dict[str, Any]:
    try:
        greeting = await asyncio.wait_for(_read_frame(reader), timeout=10)
        if greeting != {
            "type": "ready",
            "protocol": _PI_PROTOCOL,
            "version": _PI_VERSION,
        }:
            raise PlatformRuntimeError("Unsupported Pi bridge protocol or version")
    except TimeoutError, PlatformRuntimeError:
        raise PlatformRuntimeUnavailable(
            "The installed Pi bridge could not start"
        ) from None
    return greeting


def _kill_bridge(process: asyncio.subprocess.Process) -> None:
    if process.returncode is None:
        try:
            process.kill()
        except ProcessLookupError:
            pass


class PiRuntime:
    """Run the official Pi loop while this process owns credentials and effects."""

    def available(self) -> bool:
        return bool(
            shutil.which("node")
            and (PI_RUNTIME_ROOT / "bridge.mjs").is_file()
            and (
                PI_RUNTIME_ROOT / "node_modules/@earendil-works/pi-agent-core"
            ).is_dir()
        )

    def descriptor(self) -> dict[str, Any]:
        return {"type": "runtime_selected", "backend": "pi", "version": _PI_VERSION}

    async def probe(self) -> dict[str, Any]:
        node = shutil.which("node")
        status = {
            "backend": "pi",
            "expected_version": _PI_VERSION,
            "state": "not_installed",
            "version": None,
            "protocol": None,
        }
        if node is None or not self.available():
            return status
        try:
            process = await start_pi_orchestrator(node, frame_limit=_MAX_FRAME_BYTES)
        except OSError:
            return status | {"state": "unavailable"}
        try:
            await _verify_pi_greeting(process.stdout)
        except PlatformRuntimeUnavailable:
            return status | {"state": "unavailable"}
        finally:
            _kill_bridge(process)
            await process.wait()
        return status | {
            "state": "ready",
            "version": _PI_VERSION,
            "protocol": _PI_PROTOCOL,
        }

    async def run(
        self,
        *,
        messages: Sequence[Message],
        tools: Sequence[ToolDefinition],
        invoke_model: Callable[
            [list[Message], list[ToolDefinition]], Awaitable[Message | RuntimeReply]
        ],
        invoke_tool: Callable[[Message], Awaitable[Message | RuntimeToolReply]],
        before_model: Callable[[], Awaitable[Message | None]] | None = None,
        before_tool: ToolPermission | None = None,
        max_turns: int | None = None,
        on_event: EventSink | None = None,
        refresh_tools: Callable[[], Awaitable[list[ToolDefinition]]] | None = None,
        cancel_event: asyncio.Event | None = None,
        invoke_tool_batch: ToolBatch | None = None,
        parallel_tool: ParallelTool | None = None,
    ) -> RuntimeResult:
        if max_turns is not None and (type(max_turns) is not int or max_turns < 1):
            raise ValueError("max_turns must be a positive integer")
        if (invoke_tool_batch is None) != (parallel_tool is None):
            raise ValueError(
                "Tool batching requires an admission function and executor"
            )
        if cancel_event is not None and cancel_event.is_set():
            raise asyncio.CancelledError
        node = shutil.which("node")
        if node is None or not self.available():
            raise PlatformRuntimeUnavailable("The pinned Pi runtime is not installed")
        try:
            process = await start_pi_orchestrator(node, frame_limit=_MAX_FRAME_BYTES)
        except OSError:
            raise PlatformRuntimeUnavailable("Pi could not be started") from None

        execution = asyncio.create_task(
            self._drive(
                process,
                messages=list(messages),
                tools=list(tools),
                invoke_model=invoke_model,
                invoke_tool=invoke_tool,
                before_model=before_model,
                before_tool=before_tool,
                max_turns=max_turns,
                on_event=on_event,
                refresh_tools=refresh_tools,
                invoke_tool_batch=invoke_tool_batch,
                parallel_tool=parallel_tool,
            )
        )
        cancellation = (
            asyncio.create_task(cancel_event.wait())
            if cancel_event is not None
            else None
        )
        try:
            if cancellation is not None:
                completed, _ = await asyncio.wait(
                    (execution, cancellation), return_when=asyncio.FIRST_COMPLETED
                )
                if execution not in completed:
                    raise asyncio.CancelledError
            return await execution
        finally:
            if cancellation is not None:
                cancellation.cancel()
            if not execution.done():
                execution.cancel()
            tasks = [execution] if cancellation is None else [execution, cancellation]
            try:
                # Terminate the credential-free orchestrator first. Await
                # callbacks so an interrupted tool can settle its own ledger.
                _kill_bridge(process)
                await asyncio.gather(*tasks, return_exceptions=True)
            finally:
                await process.wait()

    @staticmethod
    async def _drive(
        process,
        *,
        messages,
        tools,
        invoke_model,
        invoke_tool,
        before_model,
        before_tool,
        max_turns,
        on_event,
        refresh_tools,
        invoke_tool_batch,
        parallel_tool,
    ) -> RuntimeResult:
        def native_tools(definitions):
            return [
                {
                    "schema": definition,
                    "parallel": bool(
                        before_tool is None
                        and parallel_tool
                        and parallel_tool(definition["function"]["name"])
                    ),
                }
                for definition in definitions
            ]

        reader, writer = process.stdout, process.stdin
        greeting = await _verify_pi_greeting(reader)
        await _emit(
            on_event,
            {
                "type": "runtime_verified",
                "backend": "pi",
                "version": greeting["version"],
                "protocol": greeting["protocol"],
            },
        )
        await _write_frame(
            writer,
            {
                "type": "run",
                "tools": native_tools(tools),
                "maxTurns": max_turns,
                "refreshTools": refresh_tools is not None,
                **({"beforeTool": True} if before_tool is not None else {}),
            },
        )

        produced: list[Message] = []
        pending: dict[str, Message] = {}
        executed: dict[str, Message] = {}
        permissions: dict[str, bool] = {}
        known_ids = {
            call["id"]
            for message in messages
            for call in (message.get("tool_calls") or [])
        }
        active_names = {tool["function"]["name"] for tool in tools}
        turns = 0
        continuation = None
        while True:
            event = await _read_frame(reader)
            kind = event["type"]
            if kind == "tools" and refresh_tools is not None:
                tools = await refresh_tools()
                active_names = {tool["function"]["name"] for tool in tools}
                await _write_frame(
                    writer, {"type": "tools", "tools": native_tools(tools)}
                )
            elif kind == "model":
                if pending or (max_turns is not None and turns >= max_turns):
                    raise PlatformRuntimeError("Pi requested an unadmitted model turn")
                if continuation is not None:
                    messages.append(continuation)
                    continuation = None
                if before_model is not None:
                    guidance = await before_model()
                    if guidance is not None:
                        messages.append(guidance)
                turns += 1
                await _emit(on_event, {"type": "model_started", "turn": turns})
                reply = await invoke_model(list(messages), list(tools))
                if not isinstance(reply, RuntimeReply):
                    reply = RuntimeReply(reply)
                message = reply.message
                if message.get("role") != "assistant":
                    raise PlatformRuntimeError("The model returned an invalid message")
                for call in message.get("tool_calls") or []:
                    ident = call.get("id")
                    if not isinstance(ident, str) or not ident or ident in known_ids:
                        raise PlatformRuntimeError(
                            "The model returned a repeated or empty tool call ID"
                        )
                    known_ids.add(ident)
                    pending[ident] = call
                messages.append(message)
                produced.append(message)
                continuation = reply.continue_with
                await _emit(on_event, {"type": "assistant", "message": message})
                await _write_frame(
                    writer,
                    {
                        "type": "model",
                        "message": message,
                        "stopReason": (
                            "length"
                            if reply.stop_reason in TRUNCATED_STOP_REASONS
                            else reply.stop_reason
                        ),
                        "continueWith": (
                            reply.continue_with.get("content")
                            if reply.continue_with is not None
                            else None
                        ),
                    },
                )
            elif kind == "tool_permission" and before_tool is not None:
                ident = event.get("id")
                if (
                    not isinstance(ident, str)
                    or ident != next(iter(pending), None)
                    or ident in permissions
                    or pending[ident]["function"]["name"] not in active_names
                ):
                    raise PlatformRuntimeError(
                        "Pi requested permission for an unadmitted tool call"
                    )
                decision = await before_tool(deepcopy(pending[ident]))
                if type(decision) is not bool and not (
                    isinstance(decision, str) and 0 < len(decision) <= 128
                ):
                    raise PlatformRuntimeError(
                        "The platform returned an invalid tool permission"
                    )
                allowed = decision is True
                permissions[ident] = allowed
                await _write_frame(
                    writer,
                    {
                        "type": "tool_permission",
                        "id": ident,
                        "allowed": allowed,
                        **({"reason": decision} if isinstance(decision, str) else {}),
                    },
                )
            elif kind == "tool":
                ids = event.get("ids")
                if (
                    not isinstance(ids, list)
                    or not ids
                    or ids != list(pending)[: len(ids)]
                    or any(ident in executed for ident in ids)
                ):
                    raise PlatformRuntimeError("Pi requested an unadmitted tool call")
                if before_tool is not None and (
                    len(ids) != 1 or permissions.get(ids[0]) is not True
                ):
                    raise PlatformRuntimeError("Pi requested a tool without permission")
                calls = [pending[ident] for ident in ids]
                names = [call["function"]["name"] for call in calls]
                if any(name not in active_names for name in names):
                    raise PlatformRuntimeError("Pi requested an unadmitted tool call")
                for call in calls:
                    await _emit(on_event, {"type": "tool_started", "call": call})
                if len(calls) == 1:
                    result = await invoke_tool(calls[0])
                    replies = [
                        result
                        if isinstance(result, RuntimeToolReply)
                        else RuntimeToolReply(result)
                    ]
                else:
                    if not invoke_tool_batch or not all(
                        parallel_tool(name) for name in names
                    ):
                        raise PlatformRuntimeError(
                            "Pi requested an unadmitted tool batch"
                        )
                    replies = await invoke_tool_batch(calls)
                if len(replies) != len(ids):
                    raise PlatformRuntimeError(
                        "The platform returned an invalid tool batch"
                    )
                results = {}
                for ident, reply in zip(ids, replies, strict=True):
                    message = reply.message
                    if (
                        message.get("role") != "tool"
                        or message.get("tool_call_id") != ident
                        or not isinstance(message.get("content"), str)
                        or (len(ids) > 1 and reply.terminate)
                    ):
                        raise PlatformRuntimeError(
                            "The platform returned an invalid tool result"
                        )
                    executed[ident] = message
                    results[ident] = {
                        "content": message["content"],
                        "isError": reply.is_error,
                        "terminate": reply.terminate,
                    }
                await _write_frame(writer, {"type": "tool", "results": results})
            elif kind == "tool_result":
                ident = event.get("id")
                call = pending.pop(ident, None)
                if call is None:
                    raise PlatformRuntimeError("Pi emitted an unexpected tool result")
                message = executed.pop(ident, None)
                rejected = message is None
                if before_tool is not None:
                    permissions.pop(ident, None)
                    if rejected and event.get("isError") is not True:
                        raise PlatformRuntimeError(
                            "Pi reported success for an unexecuted tool call"
                        )
                if rejected:
                    message = {
                        "role": "tool",
                        "tool_call_id": ident,
                        "content": event["content"],
                    }
                messages.append(message)
                produced.append(message)
                await _emit(
                    on_event,
                    {
                        "type": "tool_result",
                        "message": message,
                        "call": call,
                        "rejected": rejected,
                        "is_error": bool(event.get("isError")),
                    },
                )
            elif kind == "complete":
                reason = event.get("finishReason")
                if pending or reason not in {
                    "stop",
                    "tool_completed",
                    "turn_limit",
                    "length",
                }:
                    raise PlatformRuntimeError("Pi did not complete the turn")
                return RuntimeResult(produced, reason)
            else:
                raise PlatformRuntimeError("Pi bridge failed to complete the run")


def get_platform_runtime() -> PlatformRuntime:
    """Select the installed managed backend. Pi is the default."""
    return PiRuntime()
