"""Fenced JSONL sessions for explicitly admitted, daemon-owned backends."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import math
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Protocol
from uuid import uuid4

from .claude_enrollment import CLAUDE_BACKEND
from .codex_workspace_frames import MeteredCodexWorkspaceFrames
from .config import SandboxdConfig, is_immutable_image_reference
from .docker_runtime import WorkspaceResolver, WorkspaceSnapshot
from .errors import (
    CleanupFailedError,
    ConcurrencyLimitError,
    DaemonShuttingDownError,
    PolicyDeniedError,
    RequestConflictError,
    RuntimeUnavailableError,
)
from .managed_protocol import (
    BACKEND,
    MANAGED_BACKEND_ARGV,
    MAX_LINE_BYTES,
    OPENCODE_BACKEND,
    ManagedBackendStart,
    MeteredClaudeFrames,
    MeteredOpenCodeFrames,
    claude_initialize_response,
    claude_startup_notice,
    is_read_tool_reply,
    opencode_initialize_response,
    parse_line,
    validate_claude_initialize,
    validate_input,
    validate_opencode_initialize,
)
from .managed_provider_broker import (
    ProviderBroker,
    ProviderFrame,
    RegisteredProviderStart,
)
from .provider_socket import ProviderSocketBinding
from .runtime import RuntimeAdapter
from .service import _DeadlineExceeded, _detach_task, wait_task_until


@dataclass(frozen=True, slots=True)
class ManagedBackendLaunch:
    request_id: str
    workspace: WorkspaceSnapshot
    image_digest: str
    provider_binding: ProviderSocketBinding | None = field(
        default=None, repr=False, kw_only=True
    )
    backend: str = field(default=BACKEND, kw_only=True)
    read_only: bool = field(init=False, default=True)
    network_mode: str = field(init=False, default="none")

    @property
    def argv(self) -> tuple[str, ...]:
        return MANAGED_BACKEND_ARGV[self.backend]


class ManagedBackendChannel(Protocol):
    async def send_line(self, line: bytes) -> None: ...

    async def receive_line(
        self,
        maximum_bytes: int,
        *,
        on_progress: Callable[[], None],
    ) -> bytes:
        """Report actual received bytes and return a bounded line or EOF."""
        ...


class ManagedBackendRuntime(RuntimeAdapter, Protocol):
    async def open_backend(
        self,
        launch: ManagedBackendLaunch,
        *,
        cancel_event: asyncio.Event,
        deadline: float,
    ) -> ManagedBackendChannel:
        """Use the existing runtime workspace lease for the full process lifetime."""
        ...


@dataclass(slots=True)
class _Session:
    request: ManagedBackendStart
    runtime_id: str
    owner: bytes
    last_activity: float
    snapshot: WorkspaceSnapshot | None = None
    channel: ManagedBackendChannel | None = None
    state: str = "opening"
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    activity: asyncio.Event = field(default_factory=asyncio.Event)
    write_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    read_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    open_task: asyncio.Task | None = None
    read_task: asyncio.Task | None = None
    write_task: asyncio.Task | None = None
    close_task: asyncio.Task | None = None
    write_sequence: int = 0
    write_digest: bytes | None = None
    read_sequence: int = 0
    last_line: str | None = None
    expires_at: float | None = None
    provider: ProviderBroker | None = None
    opencode: MeteredOpenCodeFrames | None = None
    claude: MeteredClaudeFrames | None = None
    codex_workspace: MeteredCodexWorkspaceFrames | None = None
    registration_task: asyncio.Task | None = None


def _now() -> float:
    return asyncio.get_running_loop().time()


class ManagedBackendSessions:
    """Hold ownership until runtime cleanup and outstanding I/O are proven drained."""

    def __init__(
        self,
        config: SandboxdConfig,
        runtime: ManagedBackendRuntime | None,
        models: frozenset[str],
        *,
        idle_seconds: float = 120.0,
        poll_seconds: float = 10.0,
        opencode_image_reference: str | None = None,
        claude_image_reference: str | None = None,
        enrollment_image_digest: str | None = None,
        codex_isolated_executor: bool = False,
        authorize_provider: Callable[[RegisteredProviderStart], Awaitable[bool]]
        | None = None,
    ):
        if not all(
            math.isfinite(value) and value > 0 for value in (idle_seconds, poll_seconds)
        ):
            raise ValueError("Managed backend timing must be finite and positive")
        self._config = config
        self._runtime = runtime
        self._models = models
        if opencode_image_reference is not None and not is_immutable_image_reference(
            opencode_image_reference
        ):
            raise ValueError("OpenCode managed runtime requires an immutable image")
        if claude_image_reference is not None and not is_immutable_image_reference(
            claude_image_reference
        ):
            raise ValueError("Claude Code managed runtime requires an immutable image")
        self._diagnostic_images = {
            OPENCODE_BACKEND: opencode_image_reference,
            CLAUDE_BACKEND: claude_image_reference,
        }
        self._authorize_provider = authorize_provider
        self._enrollment_image_digest = enrollment_image_digest
        self._codex_isolated_executor = codex_isolated_executor
        self._resolver = (
            WorkspaceResolver(config.workspace_root) if config.workspace_root else None
        )
        self._idle_seconds = idle_seconds
        self._poll_seconds = poll_seconds
        self._lock = asyncio.Lock()
        self._sessions: dict[str, _Session] = {}
        self._shutting_down = False
        # JSON envelopes may expand control characters by up to six bytes.
        self.max_line_bytes = min(
            MAX_LINE_BYTES,
            config.max_output_bytes,
            max(0, (int(config.max_response_bytes or 0) - 1024) // 6),
        )

    async def open(
        self,
        request: ManagedBackendStart,
        *,
        registration: RegisteredProviderStart | None = None,
    ) -> dict:
        diagnostic = request.backend in self._diagnostic_images
        metered_diagnostic = (
            registration is not None and request.backend in {OPENCODE_BACKEND, CLAUDE_BACKEND}
        )
        image = (
            self._diagnostic_images[request.backend]
            if diagnostic
            else self._enrollment_image_digest or self._config.runner_image_digest
        )
        if (
            self._runtime is None
            or self._resolver is None
            or not is_immutable_image_reference(image)
            or (not diagnostic and not self._models)
            or not self.max_line_bytes
        ):
            raise RuntimeUnavailableError("managed backend transport is unavailable")
        assert image is not None
        if (
            not diagnostic
            and self._enrollment_image_digest is not None
            and registration is None
        ):
            raise PolicyDeniedError(
                "managed deployment requires a provider registration"
            )
        isolated_executor = (
            self._codex_isolated_executor
            and registration is not None
            and registration.workspace_mode is not None
        )
        if registration is not None:
            if (
                (diagnostic and not metered_diagnostic)
                or self._authorize_provider is None
                or registration.image_digest != image
                or registration.backend != request.backend
                or (not metered_diagnostic and registration.model_id not in self._models)
                or registration.request_id != request.request_id
                or registration.workspace_key != request.workspace_key
                or await self._authorize_provider(registration) is not True
            ):
                raise PolicyDeniedError("managed provider admission was denied")
        token = secrets.token_urlsafe(32)
        # Keep legacy execution IDs and managed process IDs independent even
        # when both paths share one runtime and its workspace lease registry.
        record = _Session(
            request,
            f"managed-{uuid4().hex}",
            hashlib.sha256(token.encode()).digest(),
            _now(),
        )
        if registration is not None:
            record.provider = ProviderBroker(
                registration,
                maximum_request_bytes=min(
                    1024 * 1024,
                    max(0, int(self._config.max_response_bytes or 0) - 1024),
                ),
                on_progress=lambda: self._progress(record),
                isolated_executor=isolated_executor,
            )
            if registration.workspace_mode is not None:
                record.codex_workspace = MeteredCodexWorkspaceFrames(
                    registration.model_id,
                    registration.workspace_mode,
                    isolated_executor=isolated_executor,
                )
        if registration is not None and request.backend == OPENCODE_BACKEND:
            record.opencode = MeteredOpenCodeFrames()
        if registration is not None and request.backend == CLAUDE_BACKEND:
            assert registration.claude_session_id is not None
            record.claude = MeteredClaudeFrames(registration.claude_session_id)
        async with self._lock:
            now = _now()
            self._sessions = {
                ident: current
                for ident, current in self._sessions.items()
                if current.expires_at is None or current.expires_at > now
            }
            if self._shutting_down:
                raise DaemonShuttingDownError()
            if request.request_id in self._sessions:
                raise RequestConflictError("backend session id has already been used")
            if len(self._sessions) >= self._config.request_ledger_capacity:
                raise ConcurrencyLimitError("backend session ledger capacity reached")
            if any(
                item.state != "closed"
                and item.request.workspace_key == request.workspace_key
                for item in self._sessions.values()
            ):
                raise RequestConflictError("backend workspace is still claimed")
            self._sessions[request.request_id] = record

        deadline = _now() + self._config.cleanup_margin_seconds
        try:
            resolution = asyncio.create_task(
                asyncio.to_thread(
                    self._resolver.resolve_snapshot, request.workspace_key
                )
            )
            record.snapshot = await wait_task_until(
                resolution, deadline, "backend workspace resolution"
            )
            if record.state != "opening":
                raise RequestConflictError("backend startup was superseded")
            self._resolver.verify_snapshot(record.snapshot)
            record.open_task = asyncio.create_task(
                self._runtime.open_backend(
                    ManagedBackendLaunch(
                        record.runtime_id,
                        record.snapshot,
                        image,
                        backend=request.backend,
                        provider_binding=record.provider.binding(record.runtime_id)
                        if record.provider is not None
                        else None,
                    ),
                    cancel_event=record.cancel_event,
                    deadline=deadline,
                )
            )
            record.channel = await wait_task_until(
                record.open_task, deadline, "backend startup"
            )
            if record.state != "opening":
                raise RequestConflictError("backend startup was superseded")
            self._resolver.verify_snapshot(record.snapshot)
        except asyncio.CancelledError:
            self._schedule_close(record)
            raise
        except Exception:
            await asyncio.shield(self._schedule_close(record))
            raise RuntimeUnavailableError("managed backend startup failed") from None
        record.state = "active"
        self._progress(record)
        _detach_task(asyncio.create_task(self._watch_idle(record)))
        if record.provider is not None:
            record.registration_task = asyncio.create_task(
                self._watch_provider_registration(record)
            )
            _detach_task(record.registration_task)
        result = {
            "backend": request.backend,
            "request_id": request.request_id,
            "session_token": token,
            "max_line_bytes": self.max_line_bytes,
        }
        if diagnostic:
            result["image_digest"] = image
        if isolated_executor:
            result["isolated_executor"] = True
        return result

    def _owned(self, request_id: str, token: str | None) -> _Session:
        record = self._sessions.get(request_id)
        if (
            record is None
            or not isinstance(token, str)
            or len(token) != 43
            or not token.isascii()
            or not hmac.compare_digest(
                record.owner, hashlib.sha256(token.encode()).digest()
            )
        ):
            raise PolicyDeniedError("backend session ownership unavailable")
        return record

    @staticmethod
    def _channel(record: _Session) -> ManagedBackendChannel:
        if record.state != "active" or record.channel is None:
            raise RequestConflictError("backend session is no longer active")
        return record.channel

    async def _verify_workspace(self, record: _Session) -> None:
        assert self._resolver is not None and record.snapshot is not None
        try:
            self._resolver.verify_snapshot(record.snapshot)
        except Exception:
            await asyncio.shield(self._schedule_close(record))
            raise PolicyDeniedError("backend workspace identity changed") from None

    @staticmethod
    def _progress(record: _Session) -> None:
        if record.state == "active":
            record.last_activity = _now()
            record.activity.set()

    async def write(
        self, request_id: str, token: str | None, sequence: int, line: bytes
    ) -> dict:
        record = self._owned(request_id, token)
        read_tool = (
            record.provider.registration.read_tool
            if record.provider is not None
            else None
        )
        if record.request.backend == OPENCODE_BACKEND:
            if record.opencode is None:
                validate_opencode_initialize(line, self.max_line_bytes, sequence)
        elif record.request.backend == CLAUDE_BACKEND:
            if record.claude is None:
                validate_claude_initialize(line, self.max_line_bytes, sequence)
        elif record.codex_workspace is None:
            allowed_models = (
                frozenset({record.provider.registration.model_id})
                if record.provider is not None
                else self._models
            )
            validate_input(
                line, self.max_line_bytes, allowed_models, read_tool=read_tool
            )
        digest = hashlib.sha256(line).digest()
        async with record.write_lock:
            channel = self._channel(record)
            await self._verify_workspace(record)
            if sequence == record.write_sequence - 1 and record.write_digest == digest:
                return {"sequence": sequence, "delivered": True}
            if sequence != record.write_sequence:
                raise RequestConflictError("backend input sequence does not match")
            if record.opencode is not None:
                record.opencode.admit_input(line, self.max_line_bytes, sequence)
            if record.claude is not None:
                record.claude.admit_input(line, self.max_line_bytes, sequence)
            if record.codex_workspace is not None:
                steer_id = record.codex_workspace.admit_input(line, self.max_line_bytes)
                if steer_id is not None:
                    assert record.provider is not None
                    record.provider.expect_workspace_steering(steer_id)
            if read_tool is not None:
                frame = parse_line(line, self.max_line_bytes)
                if is_read_tool_reply(frame):
                    assert record.provider is not None
                    record.provider.admit_native_reply(frame)
            record.write_task = asyncio.create_task(channel.send_line(line))
            try:
                await wait_task_until(
                    record.write_task,
                    _now() + self._config.cleanup_margin_seconds,
                    "backend stdin",
                )
                self._channel(record)
                await self._verify_workspace(record)
            except asyncio.CancelledError:
                self._schedule_close(record)
                raise
            except Exception:
                await asyncio.shield(self._schedule_close(record))
                raise RuntimeUnavailableError(
                    "backend input acknowledgement unavailable"
                ) from None
            record.write_digest = digest
            record.write_sequence += 1
            self._progress(record)
            return {"sequence": sequence, "delivered": True}

    async def read(self, request_id: str, token: str | None, sequence: int) -> dict:
        record = self._owned(request_id, token)
        async with record.read_lock:
            channel = self._channel(record)
            await self._verify_workspace(record)
            if sequence == record.read_sequence - 1 and record.last_line is not None:
                return {
                    "sequence": sequence,
                    "state": "ready",
                    "line": record.last_line,
                }
            if sequence != record.read_sequence:
                raise RequestConflictError("backend output sequence does not match")
            if (
                record.request.backend in self._diagnostic_images
                and record.opencode is None
                and record.claude is None
                and (sequence != 0 or record.write_sequence != 1)
            ):
                raise RequestConflictError("backend initialization is not pending")
            if record.read_task is None:
                record.read_task = asyncio.create_task(
                    self._read_backend_line(record, channel)
                )
            task = record.read_task
            done, _ = await asyncio.wait({task}, timeout=self._poll_seconds)
            self._channel(record)
            if not done:
                return {"sequence": sequence, "state": "pending"}
            if task.cancelled():
                await asyncio.shield(self._schedule_close(record))
                raise RuntimeUnavailableError("backend output channel was cancelled")
            try:
                line = task.result()
                if line == b"":
                    await asyncio.shield(self._schedule_close(record))
                    return {"sequence": sequence, "state": "closed"}
                frame = parse_line(line, self.max_line_bytes)
                await self._verify_workspace(record)
                if record.opencode is not None:
                    decoded = record.opencode.admit_output(frame, line)
                elif record.request.backend == OPENCODE_BACKEND:
                    decoded = opencode_initialize_response(frame)
                elif record.request.backend == CLAUDE_BACKEND:
                    decoded = (
                        record.claude.admit_output(frame, line)
                        if record.claude is not None
                        else claude_initialize_response(frame)
                    )
                else:
                    decoded = line.decode()
                if record.codex_workspace is not None:
                    record.codex_workspace.observe(frame)
                if (
                    frame.get("method") == "item/tool/call"
                    and record.provider is not None
                    and record.provider.registration.read_tool is not None
                    and not record.provider.observe_native_call(frame)
                ):
                    return {"sequence": sequence, "state": "pending"}
            except asyncio.CancelledError:
                # Leave a completed read cached on the task until the caller retries.
                raise
            except Exception:
                await asyncio.shield(self._schedule_close(record))
                raise RuntimeUnavailableError(
                    "backend output was not a valid bounded frame"
                ) from None
            record.last_line = decoded
            record.read_sequence += 1
            record.read_task = None
            self._progress(record)
            return {"sequence": sequence, "state": "ready", "line": decoded}

    async def _read_backend_line(
        self,
        record: _Session,
        channel: ManagedBackendChannel,
    ) -> bytes:
        def progress():
            self._progress(record)

        line = await channel.receive_line(self.max_line_bytes, on_progress=progress)
        if (
            line
            and record.request.backend == CLAUDE_BACKEND
            and claude_startup_notice(parse_line(line, self.max_line_bytes))
        ):
            return await channel.receive_line(self.max_line_bytes, on_progress=progress)
        return line

    async def _provider(self, request_id: str, token: str | None) -> ProviderBroker:
        record = self._owned(request_id, token)
        self._channel(record)
        await self._verify_workspace(record)
        if record.provider is None or self._authorize_provider is None:
            raise PolicyDeniedError("managed provider registration is unavailable")
        if await self._authorize_provider(record.provider.registration) is not True:
            self._schedule_close(record)
            raise PolicyDeniedError("managed provider registration was revoked")
        self._channel(record)
        return record.provider

    async def provider_status(
        self,
        request_id: str,
        token: str | None,
        ordinal: int | None = None,
    ) -> dict:
        return (await self._provider(request_id, token)).status(ordinal)

    async def provider_request(
        self,
        request_id: str,
        token: str | None,
        ordinal: int | None = None,
    ) -> dict:
        return (await self._provider(request_id, token)).request(ordinal)

    async def provider_frame(
        self,
        request_id: str,
        token: str | None,
        frame: ProviderFrame,
    ) -> dict:
        return (await self._provider(request_id, token)).publish(frame)

    async def close(self, request_id: str, token: str | None) -> dict:
        record = self._owned(request_id, token)
        await asyncio.shield(self._schedule_close(record))
        return {"closed": True}

    async def _watch_idle(self, record: _Session) -> None:
        idle_seconds = (
            record.provider.registration.read_idle_seconds
            if record.provider is not None
            else self._idle_seconds
        )
        while record.state == "active":
            if record.codex_workspace is not None and (
                record.codex_workspace.waiting_for_user
                or record.codex_workspace.working_in_executor
            ):
                # Native commands and manual decisions can wait without a
                # model stream. The registered owner watcher still fences them.
                record.activity.clear()
                await record.activity.wait()
                continue
            limit = idle_seconds
            if (
                (record.codex_workspace is not None and record.codex_workspace.opening_thread)
                or (record.claude is not None and record.claude.opening_session)
            ):
                # Initializing the native thread can open the detached filesystem.
                # It is control I/O before the provider has a stream to read.
                limit = self._idle_seconds
            remaining = record.last_activity + limit - _now()
            if remaining <= 0:
                await asyncio.shield(self._schedule_close(record))
                return
            record.activity.clear()
            try:
                await asyncio.wait_for(record.activity.wait(), remaining)
            except TimeoutError:
                pass

    async def _watch_provider_registration(self, record: _Session) -> None:
        assert self._authorize_provider is not None and record.provider is not None
        while record.state == "active":
            try:
                async with asyncio.timeout(self._config.cleanup_margin_seconds):
                    allowed = await self._authorize_provider(
                        record.provider.registration
                    )
            except Exception:
                allowed = False
            if allowed is not True:
                self._schedule_close(record)
                return
            try:
                await asyncio.wait_for(
                    record.cancel_event.wait(), min(1.0, self._poll_seconds)
                )
            except TimeoutError:
                pass

    def _schedule_close(self, record: _Session) -> asyncio.Task:
        if record.close_task is None:
            record.state = "closing"
            record.last_line = None
            record.cancel_event.set()
            if record.provider is not None:
                record.provider.revoke()
            record.activity.set()
            record.close_task = asyncio.create_task(self._retire(record))
            _detach_task(record.close_task)
        return record.close_task

    async def _retire(self, record: _Session) -> None:
        deadline = _now() + self._config.cleanup_margin_seconds
        tasks = [
            task
            for task in (
                record.open_task,
                record.write_task,
                record.read_task,
                record.registration_task,
            )
            if task is not None
        ]
        for task in tasks:
            if not task.done():
                task.cancel()
            _detach_task(task)
        assert self._runtime is not None
        try:
            if record.open_task is not None:
                cleanup = asyncio.create_task(
                    self._runtime.cancel(record.runtime_id, deadline=deadline)
                )
                await wait_task_until(cleanup, deadline, "managed process cancellation")
            if tasks:
                _, pending = await asyncio.wait(
                    tasks, timeout=max(0.0, deadline - _now())
                )
                if pending:
                    raise _DeadlineExceeded("managed session I/O did not drain")
            startup = record.open_task
            if (
                startup is not None
                and not startup.cancelled()
                and isinstance(startup.exception(), CleanupFailedError)
            ):
                # Before Docker returns a container ID, the startup path
                # owns the cleanup proof. A cancel lookup alone cannot see it.
                raise CleanupFailedError("managed startup cleanup did not drain")
        except BaseException:
            record.state = "fenced"
            raise CleanupFailedError("cannot confirm managed backend cleanup") from None
        record.state = "closed"
        record.channel = None
        record.last_line = None
        record.write_digest = None
        record.open_task = record.write_task = record.read_task = None
        record.registration_task = None
        record.expires_at = _now() + self._config.request_ledger_ttl_seconds

    async def shutdown(self) -> None:
        async with self._lock:
            self._shutting_down = True
            cleanups = [
                self._schedule_close(record) for record in self._sessions.values()
            ]
        if cleanups:
            results = await asyncio.gather(
                *(asyncio.shield(task) for task in cleanups), return_exceptions=True
            )
            if any(isinstance(result, BaseException) for result in results):
                raise CleanupFailedError("managed backend shutdown did not drain")
