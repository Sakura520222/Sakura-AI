"""Task-local HTTP over an exclusively mounted AF_UNIX socket."""

from __future__ import annotations

import asyncio
import logging
import math
import os
import re
import socket
import stat
import struct
import sys
import tempfile
from collections.abc import AsyncGenerator, Callable
from contextlib import aclosing, suppress
from dataclasses import dataclass, field
from pathlib import Path

from .codex_approvals import CodexApprovalMode
from .codex_tool_policy import (
    CodexReadToolSpec,
    ToolWireRejected,
    canonical,
    is_native_declaration,
)
from .errors import (
    CleanupFailedError,
    InvalidRequestError,
    RequestConflictError,
    RuntimeUnavailableError,
)
from .managed_protocol import CLAUDE_MESSAGE_EVENT_TYPES, parse_line

logger = logging.getLogger(__name__)

CONTAINER_PROVIDER_ROOT = "/run/sakura-provider"
SOCKET_NAME = "responses.sock"
OPENCODE_PROFILE_NAME = "opencode.json"
CLAUDE_PROFILE_NAME = "claude.json"
_CODEX_WORKSPACE_CATALOG_NAME = "codex-models.json"
_CODEX_STARTUP_CONFIG_NAME = "codex-config.toml"
_CODEX_STARTUP_CONFIG = (
    f'model_catalog_json = "{CONTAINER_PROVIDER_ROOT}/{_CODEX_WORKSPACE_CATALOG_NAME}"\n'
).encode()
_PROFILE_LIMIT = 16 * 1024
_HEADER_LIMIT = 8192
_BODY_LIMIT = 1024 * 1024
PROVIDER_READ_PROGRESS_FRAME = b": upstream-progress\n\n"
_FRAME_LIMIT = 256 * 1024
_CLAUDE_EVENT_HEADERS = frozenset(
    b"event: " + name.encode("ascii") for name in CLAUDE_MESSAGE_EVENT_TYPES
)
_RESPONSE_HEADERS = (
    b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
    b"Cache-Control: no-store\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n"
)
_REQUEST_HEADERS = {
    b"host",
    b"content-length",
    b"content-type",
    b"accept",
    b"connection",
    b"user-agent",
}


@dataclass(frozen=True, slots=True)
class ProviderSocketBinding:
    """Trusted enrollment owned by the task launcher, never an HTTP input."""

    runtime_id: str
    model_id: str
    open_metered_stream: Callable[[dict], AsyncGenerator[bytes]] = field(repr=False)
    read_idle_seconds: float
    read_tool: bool = False
    opencode_profile: bytes | None = field(default=None, repr=False)
    workspace_mode: CodexApprovalMode | None = field(default=None, kw_only=True)
    isolated_executor: bool = field(default=False, kw_only=True)
    codex_workspace_catalog: bytes | None = field(
        default=None, kw_only=True, repr=False
    )
    claude_profile: bytes | None = field(default=None, kw_only=True, repr=False)

    def __post_init__(self) -> None:
        if self.isolated_executor and self.workspace_mode is None:
            raise InvalidRequestError("isolated executor requires a workspace binding")
        if self.workspace_mode is not None and (
            self.read_tool or self.opencode_profile is not None
        ):
            raise InvalidRequestError("invalid workspace provider binding")
        if self.codex_workspace_catalog is not None and self.workspace_mode is None:
            raise InvalidRequestError("invalid workspace catalog binding")
        if self.claude_profile is not None and (
            self.opencode_profile is not None or self.workspace_mode is not None
        ):
            raise InvalidRequestError("invalid Claude provider binding")
        for profile in (
            self.opencode_profile, self.codex_workspace_catalog, self.claude_profile
        ):
            if profile is None:
                continue
            if (
                self.read_tool
                or not isinstance(profile, bytes)
                or not 0 < len(profile) <= _PROFILE_LIMIT
            ):
                raise InvalidRequestError("invalid managed provider profile")
            parse_line(profile + b"\n", _PROFILE_LIMIT + 1)


def _text_input(value: object) -> bool:
    if isinstance(value, str):
        return bool(value)
    if not isinstance(value, list) or not value:
        return False
    for message in value:
        if (
            not isinstance(message, dict)
            or set(message) - {"type", "role", "content"}
            or message.get("type", "message") != "message"
            or message.get("role") not in ("user", "assistant", "developer", "system")
        ):
            return False
        content = message.get("content")
        if not isinstance(content, str) and (
            not isinstance(content, list)
            or not content
            or not all(
                isinstance(part, dict)
                and set(part) == {"type", "text"}
                and part["type"] in ("input_text", "output_text")
                and isinstance(part["text"], str)
                for part in content
            )
        ):
            return False
    return True


_TEXT_FIELDS = frozenset({"model", "input", "instructions", "stream", "store", "tools"})
_NATIVE_ENVELOPE = frozenset(
    {
        "client_metadata",
        "include",
        "parallel_tool_calls",
        "prompt_cache_key",
        "reasoning",
        "text",
        "tool_choice",
    }
)
_NATIVE_METADATA = frozenset(
    {
        "x-codex-window-id",
        "turn_id",
        "x-codex-installation-id",
        "root_turn_id",
        "thread_id",
        "x-codex-turn-metadata",
        "session_id",
    }
)


def _discard_native_fields(
    request: dict, *, read_tool: CodexReadToolSpec | None = None
) -> dict:
    """Project only the observed pinned v0.170.0 envelope onto the text lane."""
    metadata = request.get("client_metadata")
    tools = request.get("tools")
    cache_key = request.get("prompt_cache_key")
    expected = canonical(read_tool.provider()) if read_tool is not None else None
    if (
        set(request) - _TEXT_FIELDS - _NATIVE_ENVELOPE
        or request.get("tool_choice") != "auto"
        or type(request.get("parallel_tool_calls")) is not bool
        or not isinstance(metadata, dict)
        or set(metadata) - _NATIVE_METADATA
        or any(
            not isinstance(value, str) or len(value) > 8192
            for value in metadata.values()
        )
        or not isinstance(cache_key, str)
        or not 0 < len(cache_key) <= 128
        or request.get("include") not in ([], ["reasoning.encrypted_content"])
        or not isinstance(tools, list)
        or len(tools) > 16
        or not all(
            is_native_declaration(item)
            or (expected is not None and canonical(item) == expected)
            for item in tools
        )
        or expected is not None
        and sum(canonical(item) == expected for item in tools) != 1
    ):
        raise InvalidRequestError("managed native Responses envelope is not admitted")
    for key_name, keys in (
        ("reasoning", {"effort", "summary"}),
        ("text", {"verbosity"}),
    ):
        selector = request.get(key_name, {})
        if (
            not isinstance(selector, dict)
            or set(selector) - keys
            or any(
                not isinstance(value, str) or len(value) > 32
                for value in selector.values()
            )
        ):
            raise InvalidRequestError(
                "managed native Responses selector is not admitted"
            )

    projected = {key: value for key, value in request.items() if key in _TEXT_FIELDS}
    messages = projected.get("input")
    if isinstance(messages, list):
        normalized = []
        for item in messages:
            if not isinstance(item, dict):
                raise InvalidRequestError("managed native Responses message is invalid")
            item_id = item.get("id")
            if item_id is not None and (
                not isinstance(item_id, str)
                or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", item_id)
            ):
                raise InvalidRequestError(
                    "managed native Responses message id is invalid"
                )
            normalized.append(
                {key: value for key, value in item.items() if key != "id"}
            )
        projected["input"] = normalized
    return {
        **projected,
        "tools": [read_tool.provider()] if read_tool is not None else [],
    }


def project_tool_request(
    request: dict,
    model_id: str,
    tool: CodexReadToolSpec,
    *,
    continuation: tuple[int, tuple[dict, ...]] | None = None,
) -> dict:
    """Project a native request after the broker has admitted its continuation."""
    if continuation is not None:
        input_count, suffix = continuation
        request = {**request, "input": request["input"][:input_count]}
    projected = _discard_native_fields(request, read_tool=tool)
    messages = projected.get("input")
    if (
        not isinstance(messages, list)
        or not _text_input(messages)
        or projected.get("model") != model_id
        or projected.get("stream") is not True
        or projected.get("store") is not False
        or not isinstance(projected.get("instructions", ""), str)
    ):
        raise InvalidRequestError("managed tool request fields are not admitted")
    if continuation is not None:
        # Reuse the attested provider items rather than the guest's
        # reserialized reasoning. The final tool result was matched exactly.
        projected["input"] = [*messages, *suffix]
        projected["tools"] = []
    return projected


def normalize_provider_request(request: dict, model_id: str) -> dict:
    if set(request) & _NATIVE_ENVELOPE:
        request = _discard_native_fields(request)
    validate_provider_request(request, model_id)
    return request


def validate_provider_request(request: dict, model_id: str) -> None:
    if (
        set(request) - {"model", "input", "instructions", "stream", "store", "tools"}
        or request.get("model") != model_id
        or request.get("stream") is not True
        or request.get("store") is not False
        or not isinstance(request.get("instructions", ""), str)
        or request.get("tools", []) != []
        or not _text_input(request.get("input"))
    ):
        raise InvalidRequestError(
            "managed provider model or request fields are not admitted"
        )


def _identity(metadata: os.stat_result) -> tuple[int, int]:
    return metadata.st_dev, metadata.st_ino


class ProviderSocket:
    """Scoped Responses calls over a Linux peer-checked private socket."""

    def __init__(
        self,
        directory: Path,
        binding: ProviderSocketBinding,
        *,
        uid: int,
        gid: int,
        read_idle: float,
        max_response_bytes: int,
        verify_owner: Callable[[], None] | None = None,
    ) -> None:
        self.directory = directory
        self.path = directory / SOCKET_NAME
        self._binding = binding
        if binding.claude_profile is not None:
            self._request_line = b"POST /v1/messages HTTP/1.1"
        elif binding.opencode_profile is not None:
            self._request_line = b"POST /v1/chat/completions HTTP/1.1"
        else:
            self._request_line = b"POST /v1/responses HTTP/1.1"
        self._uid = uid
        self._gid = gid
        self._read_idle = read_idle
        self._response_limit = max_response_bytes
        self._verify_owner = verify_owner
        self._directory_identity = _identity(directory.lstat())
        self._socket_identity: tuple[int, int] | None = None
        self._profile_identities: dict[Path, tuple[int, int]] = {}
        self._server: asyncio.Server | None = None
        self._close_lock = asyncio.Lock()
        self._connections: dict[asyncio.Task, asyncio.StreamWriter] = {}
        self._text_claimed = False
        self._multiple_requests = (
            binding.read_tool or binding.workspace_mode is not None
        )
        self._connection_limit = 2 if self._multiple_requests else 1
        self._revoked = False
        self._cleaned = False

    @classmethod
    async def open(
        cls,
        socket_root: Path,
        binding: ProviderSocketBinding,
        *,
        uid: int,
        gid: int,
        read_idle: float,
        max_response_bytes: int,
        verify_owner: Callable[[], None] | None = None,
    ) -> ProviderSocket:
        if (
            sys.platform != "linux"
            or not hasattr(socket, "SO_PEERCRED")
            or os.geteuid() != 0
        ):
            raise RuntimeUnavailableError(
                "managed provider socket requires root-owned Linux IPC"
            )
        if not math.isfinite(read_idle) or read_idle <= 0 or max_response_bytes <= 0:
            raise InvalidRequestError("managed provider transport limits are invalid")
        # sandboxd owns the root. No group or other user, symlinked parent,
        # or request-supplied path can replace the listener's name.
        root = socket_root.lstat()
        if (
            socket_root.resolve(strict=True) != socket_root
            or not stat.S_ISDIR(root.st_mode)
            or root.st_uid != 0
            or root.st_mode & 0o022
        ):
            raise RuntimeUnavailableError("managed provider socket root is unsafe")
        for ancestor in socket_root.parents:
            metadata = ancestor.lstat()
            if (
                not stat.S_ISDIR(metadata.st_mode)
                or metadata.st_uid != 0
                or (metadata.st_mode & 0o022 and not metadata.st_mode & stat.S_ISVTX)
            ):
                raise RuntimeUnavailableError(
                    "managed provider socket ancestor is unsafe"
                )
        parent = socket_root / "provider"
        parent.mkdir(mode=0o700, exist_ok=True)
        parent_metadata = parent.lstat()
        if (
            not stat.S_ISDIR(parent_metadata.st_mode)
            or parent_metadata.st_uid != 0
            or stat.S_IMODE(parent_metadata.st_mode) != 0o700
        ):
            raise RuntimeUnavailableError("managed provider socket root is unsafe")
        directory = Path(tempfile.mkdtemp(prefix="s-", dir=parent))
        relay = cls(
            directory,
            binding,
            uid=uid,
            gid=gid,
            read_idle=read_idle,
            max_response_bytes=max_response_bytes,
            verify_owner=verify_owner,
        )
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            # 0700 parent hides the socket while it is being assigned to the
            # fixed runner group. Only this session directory becomes a mount.
            os.chown(directory, 0, gid)
            os.chmod(directory, 0o710)
            if binding.opencode_profile is not None:
                relay._install_profile(OPENCODE_PROFILE_NAME, binding.opencode_profile)
            if binding.claude_profile is not None:
                relay._install_profile(CLAUDE_PROFILE_NAME, binding.claude_profile)
            if binding.codex_workspace_catalog is not None:
                relay._install_profile(
                    _CODEX_WORKSPACE_CATALOG_NAME, binding.codex_workspace_catalog
                )
                relay._install_profile(
                    _CODEX_STARTUP_CONFIG_NAME, _CODEX_STARTUP_CONFIG
                )
            listener.bind(str(relay.path))
            relay._socket_identity = _identity(relay.path.lstat())
            os.chown(relay.path, 0, gid)
            os.chmod(relay.path, 0o660)
            relay.verify()
            relay._server = await asyncio.start_unix_server(
                relay._accept,
                sock=listener,
                limit=_HEADER_LIMIT,
                backlog=2,
            )
            return relay
        except BaseException:
            listener.close()
            relay.revoke()
            relay._remove_files()
            raise

    @property
    def read_idle_ms(self) -> int:
        return math.ceil(self._read_idle * 1_000)

    @property
    def codex_startup_config(self) -> Path | None:
        path = self.directory / _CODEX_STARTUP_CONFIG_NAME
        return path if path in self._profile_identities else None

    def _install_profile(self, name: str, content: bytes) -> None:
        path = self.directory / name
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o400)
        with os.fdopen(descriptor, "wb") as target:
            self._profile_identities[path] = _identity(os.fstat(descriptor))
            os.fchown(descriptor, 0, self._gid)
            os.fchmod(descriptor, 0o440)
            target.write(content)

    def verify(self) -> None:
        if self._verify_owner is not None:
            self._verify_owner()
        directory = self.directory.lstat()
        endpoint = self.path.lstat()
        if (
            not stat.S_ISDIR(directory.st_mode)
            or directory.st_uid != 0
            or directory.st_gid != self._gid
            or stat.S_IMODE(directory.st_mode) != 0o710
            or _identity(directory) != self._directory_identity
            or not stat.S_ISSOCK(endpoint.st_mode)
            or endpoint.st_uid != 0
            or endpoint.st_gid != self._gid
            or stat.S_IMODE(endpoint.st_mode) != 0o660
            or _identity(endpoint) != self._socket_identity
        ):
            raise RuntimeUnavailableError("managed provider socket identity changed")
        for path, identity in self._profile_identities.items():
            profile = path.lstat()
            if (
                not stat.S_ISREG(profile.st_mode)
                or profile.st_uid != 0
                or profile.st_gid != self._gid
                or stat.S_IMODE(profile.st_mode) != 0o440
                or _identity(profile) != identity
            ):
                raise RuntimeUnavailableError(
                    "managed provider profile identity changed"
                )

    def _accept(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        peer = writer.get_extra_info("socket")
        try:
            size = struct.calcsize("3i")
            _, uid, gid = struct.unpack(
                "3i", peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, size)
            )
            self.verify()
        except OSError, AttributeError, RuntimeUnavailableError:
            writer.close()
            return
        if (
            self._revoked
            or uid != self._uid
            or gid != self._gid
            or len(self._connections) >= self._connection_limit
        ):
            writer.close()
            return
        task = asyncio.create_task(self._serve(reader, writer))
        self._connections[task] = writer
        task.add_done_callback(self._discard_connection)

    def _discard_connection(self, task: asyncio.Task) -> None:
        self._connections.pop(task, None)
        with suppress(asyncio.CancelledError):
            task.exception()

    async def _serve(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            try:
                request = await self._read_request(reader)
            except (InvalidRequestError, ValueError, TimeoutError) as error:
                logger.warning(
                    "Managed provider request rejected for %s: %s",
                    self._binding.runtime_id,
                    error.detail
                    if isinstance(error, InvalidRequestError)
                    else type(error).__name__,
                )
                await self._write(
                    writer,
                    b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\nConnection: close\r\n\r\n",
                )
                return
            if self._revoked or (not self._multiple_requests and self._text_claimed):
                await self._write(
                    writer,
                    b"HTTP/1.1 409 Conflict\r\nContent-Length: 0\r\nConnection: close\r\n\r\n",
                )
                return
            self.verify()
            # Only the broker can distinguish the two authorized tool call legs
            # from duplicate or premature connections.
            if not self._multiple_requests:
                self._text_claimed = True
            stream = asyncio.create_task(self._send_stream(request, writer))
            peer = asyncio.create_task(reader.read(1))
            try:
                await asyncio.wait((stream, peer), return_when=asyncio.FIRST_COMPLETED)
            finally:
                for task in (peer, stream):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(peer, stream, return_exceptions=True)
        except OSError, TimeoutError, RuntimeUnavailableError:
            pass
        finally:
            writer.close()

    async def _read(self, reader: asyncio.StreamReader, maximum: int) -> bytes:
        async with asyncio.timeout(self._read_idle):
            return await reader.read(maximum)

    async def _read_request(self, reader: asyncio.StreamReader) -> dict:
        pending = bytearray()
        while (end := pending.find(b"\r\n\r\n")) < 0:
            if len(pending) >= _HEADER_LIMIT:
                raise InvalidRequestError("managed provider headers are too large")
            chunk = await self._read(reader, min(4096, _HEADER_LIMIT - len(pending)))
            if not chunk:
                raise InvalidRequestError("managed provider request is incomplete")
            pending.extend(chunk)
        head = bytes(pending[:end]).split(b"\r\n")
        if head[0] != self._request_line:
            raise InvalidRequestError("managed provider endpoint is not allowed")
        headers = {}
        for line in head[1:]:
            name, separator, value = line.partition(b":")
            name = name.lower()
            if (
                not separator
                or name not in _REQUEST_HEADERS
                or name in headers
                or any(char < 32 or char > 126 for char in value)
            ):
                raise InvalidRequestError("managed provider header is not allowed")
            headers[name] = value.strip()
        length = headers.get(b"content-length", b"")
        if (
            headers.get(b"host") != b"localhost"
            or headers.get(b"content-type") != b"application/json"
            or not length.isdigit()
            or len(length) > 7
            or not 1 <= int(length) <= _BODY_LIMIT
        ):
            raise InvalidRequestError("managed provider request headers are invalid")
        expected = int(length)
        body = pending[end + 4 :]
        if len(body) > expected:
            raise InvalidRequestError("managed provider pipelining is disabled")
        while len(body) < expected:
            chunk = await self._read(reader, min(65536, expected - len(body)))
            if not chunk:
                raise InvalidRequestError("managed provider body is incomplete")
            body.extend(chunk)
        request = parse_line(bytes(body) + b"\n", _BODY_LIMIT + 1)
        if self._multiple_requests or (
            self._binding.opencode_profile is not None
            or self._binding.claude_profile is not None
        ):
            # The registered App relay verifies this backend's request before egress.
            return request
        return normalize_provider_request(request, self._binding.model_id)

    async def _write(self, writer: asyncio.StreamWriter, payload: bytes) -> None:
        writer.write(payload)
        async with asyncio.timeout(self._read_idle):
            await writer.drain()

    def _valid_stream_frame(self, frame: bytes) -> bool:
        if frame == PROVIDER_READ_PROGRESS_FRAME:
            return True
        if self._binding.claude_profile is not None:
            event, separator, frame = frame.partition(b"\n")
            if not separator or event not in _CLAUDE_EVENT_HEADERS:
                return False
        return (
            frame.startswith(b"data: ")
            and frame.endswith(b"\n\n")
            and b"\n" not in frame[:-2]
        )

    async def _send_stream(self, request: dict, writer: asyncio.StreamWriter) -> None:
        sent = 0
        async with aclosing(self._binding.open_metered_stream(request)) as events:
            # Do not announce streaming until the backend has actually opened
            # the scoped, metered response and supplied one bounded event.
            while not self._revoked:
                try:
                    async with asyncio.timeout(self._read_idle):
                        frame = await anext(events)
                except (
                    InvalidRequestError,
                    ToolWireRejected,
                    RequestConflictError,
                ) as error:
                    if sent:
                        raise
                    if isinstance(error, RequestConflictError):
                        status = b"409 Conflict"
                    else:
                        status = b"400 Bad Request"
                        logger.warning(
                            "Managed provider body rejected for %s: %s",
                            self._binding.runtime_id,
                            str(error),
                        )
                    await self._write(
                        writer,
                        b"HTTP/1.1 "
                        + status
                        + b"\r\nContent-Length: 0\r\nConnection: close\r\n\r\n",
                    )
                    return
                except StopAsyncIteration:
                    if sent and not self._revoked:
                        await self._write(writer, b"0\r\n\r\n")
                    return
                if self._revoked:
                    return
                if (
                    not isinstance(frame, bytes)
                    or not 1 <= len(frame) <= _FRAME_LIMIT
                    or not self._valid_stream_frame(frame)
                    or sent + len(frame) > self._response_limit
                ):
                    return
                self.verify()
                if not sent:
                    await self._write(writer, _RESPONSE_HEADERS)
                await self._write(
                    writer, f"{len(frame):x}\r\n".encode() + frame + b"\r\n"
                )
                sent += len(frame)

    def revoke(self) -> None:
        if self._revoked:
            return
        self._revoked = True
        if self._server is not None:
            self._server.close()
        for task, writer in tuple(self._connections.items()):
            writer.close()
            task.cancel()

    async def close(self, deadline: float) -> None:
        self.revoke()
        try:
            async with asyncio.timeout_at(deadline):
                async with self._close_lock:
                    if self._cleaned:
                        return
                    if self._server is not None:
                        await self._server.wait_closed()
                    tasks = tuple(self._connections)
                    if tasks:
                        await asyncio.wait(tasks)
                    self._remove_files()
                    self._cleaned = True
        except TimeoutError as exc:
            raise CleanupFailedError("managed provider socket did not drain") from exc

    def _remove_files(self) -> None:
        try:
            if _identity(self.directory.lstat()) != self._directory_identity:
                raise CleanupFailedError("managed provider socket directory changed")
            if self._socket_identity is not None:
                with suppress(FileNotFoundError):
                    if _identity(self.path.lstat()) != self._socket_identity:
                        raise CleanupFailedError(
                            "managed provider socket identity changed"
                        )
                    self.path.unlink()
            for profile, identity in self._profile_identities.items():
                with suppress(FileNotFoundError):
                    if _identity(profile.lstat()) != identity:
                        raise CleanupFailedError("managed provider profile changed")
                    profile.unlink()
            self.directory.rmdir()
        except OSError as exc:
            raise CleanupFailedError(
                "managed provider socket files were not removed"
            ) from exc
