"""Claude Code control frames over a fenced sandboxd connection."""

import asyncio
import math
from dataclasses import dataclass, field
from uuid import UUID

from backend.services.agent_team.sandbox_client import SandboxExecutionRunner
from backend.services.agent_team.subagents import drain_cleanup
from backend.services.claude_code_contract import ClaudeCodeError, ClaudeCodeLaunch
from backend.services.sandbox_initialization import SandboxBackendConnection
from sandboxer.src.sakura_ai_sandboxer.claude_enrollment import (
    CLAUDE_BACKEND,
    CLAUDE_CLI_VERSION,
    CLAUDE_INIT_ID,
    CLAUDE_SDK_VERSION,
)

_INITIALIZE = {
    "type": "control_request",
    "request_id": CLAUDE_INIT_ID,
    "request": {"subtype": "initialize", "hooks": None},
}
_INITIALIZED = {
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


class SandboxClaudeSession:
    """An admitted SDK handshake followed by one native turn."""

    def __init__(self, connection: SandboxBackendConnection, launch: ClaudeCodeLaunch):
        self._connection = connection
        self._launch = launch
        self._started = False
        self._finished = False

    async def receive(self) -> dict | None:
        if self._finished:
            return None
        if not self._started:
            await self._connection.send(_INITIALIZE)
            if await self._connection.receive() != _INITIALIZED:
                raise ClaudeCodeError("claude_initialization_unverified")
            await self._connection.send(self._launch.sdk_user_message())
            self._started = True
        frame = await self._connection.receive()
        self._finished = frame is None or frame.get("type") == "result"
        return frame

    async def interrupt(self) -> None:
        await self._connection.aclose()

    async def aclose(self) -> None:
        await self._connection.aclose()


@dataclass(frozen=True)
class ClaudeInitializationProof:
    backend: str = field(default=CLAUDE_BACKEND, init=False)
    sdk_version: str = field(default=CLAUDE_SDK_VERSION, init=False)
    cli_version: str = field(default=CLAUDE_CLI_VERSION, init=False)
    model_available: bool = field(default=False, init=False)
    write_tools_available: bool = field(default=False, init=False)


async def probe_claude_code(
    runner: SandboxExecutionRunner,
    *,
    isolation_id: UUID,
    image_digest: str,
    read_idle_seconds: float,
    cancel_event: asyncio.Event | None = None,
) -> ClaudeInitializationProof:
    if not math.isfinite(read_idle_seconds) or read_idle_seconds <= 0:
        raise ValueError("A finite positive read-inactivity interval is required")
    if cancel_event is not None and cancel_event.is_set():
        raise asyncio.CancelledError
    connection = SandboxBackendConnection(
        runner,
        backend=CLAUDE_BACKEND,
        isolation_id=isolation_id,
        image_digest=image_digest,
    )

    async def initialize() -> None:
        await connection.send(_INITIALIZE)
        async with asyncio.timeout(read_idle_seconds):
            reply = await connection.receive()
        if reply != _INITIALIZED:
            raise ClaudeCodeError("claude_initialization_unverified")

    exchange = asyncio.create_task(initialize())
    cancellation = (
        asyncio.create_task(cancel_event.wait()) if cancel_event is not None else None
    )

    async def cleanup() -> None:
        tasks = [exchange]
        if cancellation is not None:
            tasks.append(cancellation)
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await connection.aclose()

    try:
        if cancellation is not None:
            await asyncio.wait(
                (exchange, cancellation), return_when=asyncio.FIRST_COMPLETED
            )
            if cancellation.done():
                raise asyncio.CancelledError
        try:
            await exchange
        except TimeoutError:
            raise ClaudeCodeError("claude_initialization_idle") from None
        except ClaudeCodeError:
            raise
        except Exception:
            raise ClaudeCodeError("claude_initialization_unavailable") from None
    except BaseException as failure:
        try:
            await drain_cleanup(cleanup())
        except Exception:
            failure.add_note("claude_cleanup_failed")
        raise
    try:
        await drain_cleanup(cleanup())
    except Exception:
        raise ClaudeCodeError("claude_cleanup_failed") from None
    return ClaudeInitializationProof()
