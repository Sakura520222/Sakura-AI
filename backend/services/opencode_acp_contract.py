"""Isolated OpenCode v1.19.6 protocol contracts over ACP v1."""

import asyncio
import hashlib
import json
import math
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Protocol
from uuid import UUID

from backend.services.platform_runtime import PlatformRuntimeError

_VERSION = "1.19.6"
_PROTOCOL = 1
_MODE = "sakura-text"
_CWD = "/workspace"
OPENCODE_RELAY_MODEL = "sakura/selected"
_SESSION_ID = re.compile(r"ses_[A-Za-z0-9_-]{1,124}")
_MESSAGE_ID = re.compile(r"msg_[A-Za-z0-9_-]{1,124}")
_MODEL_ID = re.compile(r"[A-Za-z0-9_.-]{1,50}/[A-Za-z0-9_./:@-]{1,160}")
_EMPTY_OR_SLASH_PROMPT = re.compile(r"^[\s\ufeff]*(?:/|$)")
_MAX_PROMPT_BYTES = 64 * 1024
_MAX_TRANSCRIPT_BYTES = 512 * 1024
_STOP_REASONS = ("end_turn", "cancelled", "max_tokens", "refusal")
# ACP 1.19.6 also advertises the built-in customize-opencode skill. The
# composer still rejects slash prompts before sending any session/prompt.
_BUILTIN_COMMANDS = ("init", "review", "compact", "customize-opencode")


class OpenCodeError(PlatformRuntimeError):
    """Fixed diagnostics only. Peer error messages may contain private data."""


@dataclass(frozen=True, slots=True)
class OpenCodeProviderRelay:
    """Model limits and the loopback listener owned by the isolated launcher."""

    port: int
    context_tokens: int
    output_tokens: int

    def __post_init__(self) -> None:
        if (
            type(self.port) is not int
            or not 1 <= self.port <= 65535
            or type(self.context_tokens) is not int
            or type(self.output_tokens) is not int
            or not 0 < self.output_tokens <= self.context_tokens
        ):
            raise ValueError("Invalid OpenCode provider relay")


@dataclass(frozen=True)
class OpenCodeLaunch:
    isolation_id: UUID
    model: str | None = None
    provider_relay: OpenCodeProviderRelay | None = None
    version: str = field(default=_VERSION, init=False)
    argv: tuple[str, ...] = field(
        default=(
            "acp",
            "--cwd",
            _CWD,
            "--hostname",
            "127.0.0.1",
            "--port",
            "0",
            "--no-mdns",
        ),
        init=False,
    )

    def trusted_environment(self) -> dict[str, str]:
        """Fixed settings overlay. The isolated host must supply a clean environment."""
        if self.model is None:
            raise OpenCodeError("opencode_model_unavailable")
        configuration = {
            "model": self.model,
            "small_model": self.model,
            "enabled_providers": [self.model.split("/", 1)[0]],
            "default_agent": _MODE,
            "agent": {
                _MODE: {"mode": "primary", "permission": {"*": "deny"}},
                "title": {"disable": True},
                "summary": {"disable": True},
            },
            "permission": {"*": "deny"},
            "share": "disabled",
            "snapshot": False,
            "plugin": [],
            "mcp": {},
        }
        if (relay := self.provider_relay) is not None:
            if self.model != OPENCODE_RELAY_MODEL:
                raise OpenCodeError("opencode_model_mismatch")
            configuration["provider"] = {
                "sakura": {
                    "name": "Sakura AI",
                    "npm": "@ai-sdk/openai-compatible",
                    "options": {
                        "apiKey": "sakura-loopback",
                        "baseURL": f"http://127.0.0.1:{relay.port}/v1",
                        "timeout": False,
                        "headerTimeout": False,
                        "chunkTimeout": False,
                    },
                    "models": {
                        "selected": {
                            "name": "Selected model",
                            "limit": {
                                "context": relay.context_tokens,
                                "output": relay.output_tokens,
                            },
                            "tool_call": False,
                            "attachment": False,
                            "reasoning": False,
                        },
                    },
                }
            }
        return {
            "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
            "OPENCODE_DISABLE_AUTOUPDATE": "1",
            "OPENCODE_DISABLE_MODELS_FETCH": "1",
            "OPENCODE_DISABLE_AUTOCOMPACT": "1",
            "OPENCODE_DISABLE_LSP_DOWNLOAD": "1",
            "OPENCODE_DISABLE_DEFAULT_PLUGINS": "1",
            "OPENCODE_PERMISSION": '{"*":"deny"}',
            "OPENCODE_CONFIG_CONTENT": json.dumps(configuration),
        }


class OpenCodeConnection(Protocol):
    @property
    def isolation_id(self) -> UUID: ...

    async def send(self, frame: dict) -> None: ...

    async def receive(self) -> dict | None:
        """Read a single decoded JSON-RPC frame, or None after disconnection."""

    async def aclose(self) -> None:
        """Close and await the isolated owner. No execution may outlive this call."""


class OpenCodeTransport(Protocol):
    def open(self, launch: OpenCodeLaunch) -> OpenCodeConnection:
        """Create a nonblocking handle in the supplied private isolation scope."""


@dataclass(frozen=True)
class OpenCodeResult:
    session_id: str
    stop_reason: str
    text: str = field(repr=False)


@dataclass(frozen=True)
class OpenCodeProbeResult:
    backend: str = field(default="opencode_acp", init=False)
    version: str = field(default=_VERSION, init=False)
    protocol: int = field(default=_PROTOCOL, init=False)
    model_available: bool = field(default=False, init=False)
    write_tools_available: bool = field(default=False, init=False)


@dataclass(frozen=True)
class _Checkpoint:
    session_id: str
    history_digest: str


def _object(value: object) -> dict:
    if not isinstance(value, dict):
        raise OpenCodeError("opencode_invalid_frame")
    return value


def _identifier(value: object, pattern: re.Pattern[str]) -> str:
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise OpenCodeError("opencode_invalid_identity")
    return value


def _text_bytes(value: object) -> int:
    if not isinstance(value, str):
        raise OpenCodeError("opencode_invalid_text")
    try:
        return len(value.encode("utf-8"))
    except UnicodeEncodeError:
        raise OpenCodeError("opencode_invalid_text") from None


class _History:
    def __init__(self):
        self.items: list[tuple[str, str, list[str]]] = []
        self._ids: set[str] = set()
        self._bytes = 0

    def add(self, kind: str, identity: str, text: str) -> None:
        self._bytes += _text_bytes(text)
        if self._bytes > _MAX_TRANSCRIPT_BYTES:
            raise OpenCodeError("opencode_transcript_too_large")
        if not self.items or self.items[-1][:2] != (kind, identity):
            if identity in self._ids or len(self.items) >= 128:
                raise OpenCodeError("opencode_invalid_history")
            self._ids.add(identity)
            self.items.append((kind, identity, []))
        if text:
            self.items[-1][2].append(text)

    def digest(self) -> str:
        canonical = [
            (kind, identity, "".join(chunks)) for kind, identity, chunks in self.items
        ]
        return hashlib.sha256(
            json.dumps(canonical, ensure_ascii=False).encode()
        ).hexdigest()


class _TurnEvents:
    def __init__(
        self,
        session_id: str | None = None,
        *,
        replay: bool = False,
        on_text: Callable[[str], None] | None = None,
    ):
        self.session_id = session_id
        self.replay = replay
        self.on_text = on_text
        self.history = _History()

    def bind(self, session_id: str) -> None:
        if self.session_id is not None and self.session_id != session_id:
            raise OpenCodeError("opencode_session_mismatch")
        self.session_id = session_id

    def accept(self, params: dict) -> None:
        session_id = _identifier(params.get("sessionId"), _SESSION_ID)
        update = _object(params.get("update"))
        kind = update.get("sessionUpdate")
        if params.get("_meta") not in (None, {}) or update.get("_meta") not in (
            None,
            {},
        ):
            raise OpenCodeError("opencode_unexpected_capability")
        if self.session_id is None and kind != "available_commands_update":
            raise OpenCodeError("opencode_session_mismatch")
        self.bind(session_id)
        if kind == "available_commands_update":
            _verify_commands(update)
            return
        if kind == "usage_update":
            # Advancing a prompt is independent of draft aggregate usage.
            return
        if kind not in (
            "agent_message_chunk",
            "agent_thought_chunk",
            "user_message_chunk",
        ):
            raise OpenCodeError("opencode_unexpected_capability")
        if kind == "user_message_chunk" and not self.replay:
            raise OpenCodeError("opencode_unexpected_capability")
        content = _object(update.get("content"))
        if content.get("type") != "text" or not isinstance(content.get("text"), str):
            raise OpenCodeError("opencode_unexpected_capability")
        if kind == "agent_thought_chunk":
            return
        message_id = _identifier(update.get("messageId"), _MESSAGE_ID)
        if (
            not self.replay
            and self.history.items
            and self.history.items[0][1] != message_id
        ):
            raise OpenCodeError("opencode_unexpected_message")
        self.history.add(kind, message_id, content["text"])
        if self.on_text and content["text"]:
            self.on_text(content["text"])


def _verify_commands(update: dict) -> None:
    commands = update.get("availableCommands")
    if not isinstance(commands, list) or any(
        _object(command).get("name") not in _BUILTIN_COMMANDS for command in commands
    ):
        raise OpenCodeError("opencode_unexpected_capability")


class _ACPConnection:
    def __init__(
        self,
        connection: OpenCodeConnection,
        read_idle: float,
        *,
        owns_provider_idle: bool = False,
    ):
        self.connection = connection
        self.read_idle = read_idle
        self.owns_provider_idle = owns_provider_idle
        self.active_prompt: str | None = None
        self.cancel_sent = False
        self._request_id = 0

    async def exchange(
        self,
        method: str,
        params: dict,
        update: Callable[[dict], None] | None = None,
        *,
        stop: asyncio.Event | None = None,
        prompt_session: str | None = None,
    ) -> dict:
        if stop is not None and stop.is_set():
            raise asyncio.CancelledError
        self._request_id += 1
        request_id = self._request_id
        if prompt_session is not None:
            self.active_prompt = prompt_session
        await self._send(
            {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
        )
        if stop is None:
            return await self._response(request_id, update)
        response = asyncio.create_task(self._response(request_id, update))
        cancellation = asyncio.create_task(stop.wait())
        try:
            await asyncio.wait(
                (response, cancellation), return_when=asyncio.FIRST_COMPLETED
            )
            if response.done():
                return await response
            if self.active_prompt is None:
                raise asyncio.CancelledError
            await self.cancel()
            return await response
        finally:
            for task in (response, cancellation):
                if not task.done():
                    task.cancel()
            await asyncio.gather(response, cancellation, return_exceptions=True)

    async def cancel(self) -> None:
        if self.active_prompt is None or self.cancel_sent:
            return
        self.cancel_sent = True
        await self._send(
            {
                "jsonrpc": "2.0",
                "method": "session/cancel",
                "params": {"sessionId": self.active_prompt},
            }
        )

    async def close(self) -> None:
        try:
            await self.cancel()
        finally:
            try:
                await self.connection.aclose()
            except Exception:
                raise OpenCodeError("opencode_cleanup_failed") from None

    async def _send(self, frame: dict) -> None:
        try:
            await self.connection.send(frame)
        except Exception:
            raise OpenCodeError(self._disconnected("opencode_disconnected")) from None

    def _disconnected(self, setup_error: str) -> str:
        return "opencode_outcome_unknown" if self.active_prompt else setup_error

    async def _response(
        self, request_id: int, update: Callable[[dict], None] | None
    ) -> dict:
        while True:
            try:
                idle = (
                    None
                    if self.owns_provider_idle and self.active_prompt is not None
                    else self.read_idle
                )
                async with asyncio.timeout(idle):
                    frame = await self.connection.receive()
            except TimeoutError:
                raise OpenCodeError(
                    self._disconnected("opencode_stream_idle")
                ) from None
            except Exception:
                raise OpenCodeError(
                    self._disconnected("opencode_disconnected")
                ) from None
            if frame is None:
                raise OpenCodeError(self._disconnected("opencode_disconnected"))
            frame = _object(frame)
            if frame.get("jsonrpc") != "2.0":
                raise OpenCodeError("opencode_invalid_frame")
            if "method" in frame:
                if "result" in frame or "error" in frame:
                    raise OpenCodeError("opencode_invalid_frame")
                await self._inbound(frame, update)
                continue
            if (
                type(frame.get("id")) is not int
                or frame["id"] != request_id
                or ("error" in frame) == ("result" in frame)
            ):
                raise OpenCodeError("opencode_response_mismatch")
            if "error" in frame:
                error = _object(frame["error"])
                if error.get("code") == -32800 and self.active_prompt is not None:
                    return {"stopReason": "cancelled"}
                raise OpenCodeError(self._disconnected("opencode_request_rejected"))
            return _object(frame["result"])

    async def _inbound(
        self, frame: dict, update: Callable[[dict], None] | None
    ) -> None:
        name = frame["method"]
        if "id" not in frame:
            if name != "session/update" or update is None:
                raise OpenCodeError("opencode_unexpected_capability")
            update(_object(frame.get("params")))
            return
        request_id = frame["id"]
        if type(request_id) not in (str, int):
            raise OpenCodeError("opencode_invalid_frame")
        params = _object(frame.get("params", {}))
        if (
            name == "session/request_permission"
            and self.active_prompt is not None
            and params.get("sessionId") == self.active_prompt
        ):
            await self._send(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "result": {"outcome": {"outcome": "cancelled"}},
                }
            )
        else:
            await self._send(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "error": {"code": -32601, "message": "Method not available"},
                }
            )
        raise OpenCodeError("opencode_unexpected_capability")


def _verify_config(result: dict, model: str) -> None:
    options = result.get("configOptions")
    if not isinstance(options, list):
        raise OpenCodeError("opencode_config_mismatch")
    values = {}
    for item in options:
        option = _object(item)
        key = option.get("id")
        if (
            key not in ("model", "mode", "effort")
            or key in values
            or option.get("type") != "select"
        ):
            raise OpenCodeError("opencode_config_mismatch")
        values[key] = option.get("currentValue")
    if values.get("model") != model or values.get("mode") != _MODE:
        raise OpenCodeError("opencode_config_mismatch")


async def _initialize(rpc: _ACPConnection, stop: asyncio.Event | None) -> dict:
    info = await rpc.exchange(
        "initialize",
        {
            "protocolVersion": _PROTOCOL,
            "clientCapabilities": {
                "fs": {"readTextFile": False, "writeTextFile": False},
                "terminal": False,
            },
        },
        stop=stop,
    )
    agent = _object(info.get("agentInfo"))
    if (
        type(info.get("protocolVersion")) is not int
        or info["protocolVersion"] != _PROTOCOL
        or agent.get("name") != "OpenCode"
        or agent.get("version") != _VERSION
    ):
        raise OpenCodeError("opencode_version_mismatch")
    return info


async def probe_opencode(
    transport: OpenCodeTransport,
    *,
    isolation_id: UUID,
    read_idle_seconds: float,
    cancel_event: asyncio.Event | None = None,
) -> OpenCodeProbeResult:
    """Verify the exact ACP peer and close it before reporting readiness."""
    if (
        not isinstance(isolation_id, UUID)
        or not math.isfinite(read_idle_seconds)
        or read_idle_seconds <= 0
    ):
        raise ValueError(
            "An isolated scope and a finite read-inactivity interval are required"
        )
    if cancel_event is not None and cancel_event.is_set():
        raise asyncio.CancelledError
    try:
        wire = transport.open(OpenCodeLaunch(isolation_id))
    except Exception:
        raise OpenCodeError("opencode_disconnected") from None
    rpc = _ACPConnection(wire, read_idle_seconds)
    try:
        if wire.isolation_id != isolation_id:
            raise OpenCodeError("opencode_scope_mismatch")
        await _initialize(rpc, cancel_event)
    except BaseException as failure:
        try:
            await OpenCodeAdapter._close(rpc)
        except OpenCodeError:
            failure.add_note("opencode_cleanup_failed")
        raise
    await OpenCodeAdapter._close(rpc)
    return OpenCodeProbeResult()


class OpenCodeAdapter:
    def __init__(
        self,
        transport: OpenCodeTransport,
        *,
        isolation_id: UUID,
        model: str,
        read_idle_seconds: float,
        provider_relay: OpenCodeProviderRelay | None = None,
    ):
        if not isinstance(isolation_id, UUID) or not _MODEL_ID.fullmatch(model):
            raise ValueError(
                "An isolated scope and a provider/model identity are required"
            )
        if not math.isfinite(read_idle_seconds) or read_idle_seconds <= 0:
            raise ValueError("A finite positive read-inactivity interval is required")
        self._transport = transport
        self._launch = OpenCodeLaunch(isolation_id, model, provider_relay)
        self._read_idle = read_idle_seconds
        self._checkpoint: _Checkpoint | None = None
        self._running = asyncio.Lock()

    async def run(
        self,
        prompt: str,
        *,
        resume: bool = False,
        cancel_event: asyncio.Event | None = None,
        on_text: Callable[[str], None] | None = None,
    ) -> OpenCodeResult:
        if (
            not isinstance(prompt, str)
            or _EMPTY_OR_SLASH_PROMPT.match(prompt)
            or _text_bytes(prompt) > _MAX_PROMPT_BYTES
        ):
            raise OpenCodeError("opencode_invalid_prompt")
        if self._running.locked():
            raise OpenCodeError("opencode_turn_active")
        async with self._running:
            if cancel_event is not None and cancel_event.is_set():
                raise asyncio.CancelledError
            checkpoint = self._checkpoint if resume else None
            if resume and checkpoint is None:
                raise OpenCodeError("opencode_no_verified_checkpoint")
            self._checkpoint = None
            try:
                wire = self._transport.open(self._launch)
            except Exception:
                raise OpenCodeError("opencode_disconnected") from None
            rpc = _ACPConnection(
                wire,
                self._read_idle,
                owns_provider_idle=self._launch.provider_relay is not None,
            )
            try:
                if wire.isolation_id != self._launch.isolation_id:
                    raise OpenCodeError("opencode_scope_mismatch")
                result, verified = await self._run(
                    rpc, prompt, checkpoint, cancel_event, on_text
                )
            except BaseException as failure:
                try:
                    await self._close(rpc)
                except OpenCodeError:
                    failure.add_note("opencode_cleanup_failed")
                raise
            await self._close(rpc)
            self._checkpoint = verified
            return result

    async def _run(
        self,
        rpc: _ACPConnection,
        prompt: str,
        checkpoint: _Checkpoint | None,
        stop: asyncio.Event | None,
        on_text: Callable[[str], None] | None,
    ) -> tuple[OpenCodeResult, _Checkpoint | None]:
        info = await _initialize(rpc, stop)
        capabilities = _object(info.get("agentCapabilities", {}))
        params = {"cwd": _CWD, "mcpServers": []}
        assert self._launch.model is not None
        if checkpoint is not None:
            if capabilities.get("loadSession") is not True:
                raise OpenCodeError("opencode_load_unavailable")
            events = await self._load_history(rpc, params, checkpoint.session_id, stop)
            if events.history.digest() != checkpoint.history_digest:
                raise OpenCodeError("opencode_history_mismatch")
        else:
            events = _TurnEvents()
            session = await rpc.exchange(
                "session/new", params, events.accept, stop=stop
            )
            events.bind(_identifier(session.get("sessionId"), _SESSION_ID))
            if events.history.items:
                raise OpenCodeError("opencode_unexpected_message")
            _verify_config(session, self._launch.model)
        session_id = _identifier(events.session_id, _SESSION_ID)
        history = events.history

        def emit(text: str) -> None:
            if on_text is not None and (stop is None or not stop.is_set()):
                on_text(text)

        turn = _TurnEvents(session_id, on_text=emit)
        response = await rpc.exchange(
            "session/prompt",
            {
                "sessionId": session_id,
                "prompt": [{"type": "text", "text": prompt}],
            },
            turn.accept,
            stop=stop,
            prompt_session=session_id,
        )
        if response.get("sessionId", session_id) != session_id:
            raise OpenCodeError("opencode_session_mismatch")
        reason = response.get("stopReason")
        if reason not in _STOP_REASONS or response.get("_meta") not in (None, {}):
            raise OpenCodeError("opencode_outcome_unknown")
        rpc.active_prompt = None
        text = "".join(part for _, _, chunks in turn.history.items for part in chunks)
        verified = None
        if reason == "end_turn" and text:
            _, identity, _ = turn.history.items[0]
            user_message_id = response.get("userMessageId")
            replay = None
            if (
                user_message_id is None
                and capabilities.get("loadSession") is True
                and (stop is None or not stop.is_set())
            ):
                # ACP can finish a prompt without echoing the user-message ID.
                # Read the session's actual stored pair before allowing a resume.
                replay = await self._load_history(rpc, params, session_id, stop)
                items = replay.history.items
                if (
                    len(items) != len(history.items) + 2
                    or items[-2][0] != "user_message_chunk"
                ):
                    raise OpenCodeError("opencode_history_mismatch")
                user_message_id = items[-2][1]
            if user_message_id is not None:
                history.add(
                    "user_message_chunk",
                    _identifier(user_message_id, _MESSAGE_ID),
                    prompt,
                )
                history.add("agent_message_chunk", identity, text)
                digest = history.digest()
                if replay is not None and replay.history.digest() != digest:
                    raise OpenCodeError("opencode_history_mismatch")
                verified = _Checkpoint(session_id, digest)
        return OpenCodeResult(session_id, reason, text), verified

    async def _load_history(
        self,
        rpc: _ACPConnection,
        params: dict,
        session_id: str,
        stop: asyncio.Event | None,
    ) -> _TurnEvents:
        events = _TurnEvents(session_id, replay=True)
        session = await rpc.exchange(
            "session/load", params | {"sessionId": session_id}, events.accept, stop=stop
        )
        if session.get("sessionId", session_id) != session_id:
            raise OpenCodeError("opencode_history_mismatch")
        assert self._launch.model is not None
        _verify_config(session, self._launch.model)
        return events

    @staticmethod
    async def _close(rpc: _ACPConnection) -> None:
        task = asyncio.create_task(rpc.close())
        cancelled = False
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                cancelled = True
            except OpenCodeError:
                break
        if cancelled:
            if not task.cancelled():
                task.exception()
            raise asyncio.CancelledError
        task.result()
