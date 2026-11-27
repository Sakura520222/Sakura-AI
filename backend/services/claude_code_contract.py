"""Text-only Claude Code Agent SDK event contract for injected isolated transports.

The SDK owns its upstream model calls. This contract does not register a
runtime or provide a launcher, credentials, tooling, or billing admission.
"""

import asyncio
import math
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Literal, Protocol
from uuid import UUID, uuid4

from backend.core.ai_protocol.models import UnifiedUsage, usage_from_mapping
from backend.services.platform_runtime import PlatformRuntimeError

_MODEL = re.compile(r"claude-[a-z0-9][a-z0-9.-]{1,119}")
_MESSAGE = re.compile(r"msg_[A-Za-z0-9_-]{1,123}")
_CLI_VERSION = re.compile(r"[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,4}")
_MIN_CLI_VERSION = (2, 1, 259)  # The no-prompt mode must be supported.
_MAX_PROMPT = 64 * 1024
_MAX_TEXT = 256 * 1024
_MAX_BLOCKS = 128
_PINNED_TEXT_CLI = "2.1.328"
_PINNED_TEXT_AGENTS = ["claude", "Explore", "general-purpose", "Plan"]
_PINNED_TEXT_PLUGINS = [
    {"name": name, "path": "builtin", "source": f"{name}@builtin"}
    for name in (
        "cc-plugin-agents-md", "cc-plugin-privacy", "cc-plugin-plugin-authoring"
    )
]
_USAGE_FIELDS = (
    "input_tokens",
    "output_tokens",
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
)
_STOP_REASONS = frozenset(
    {
        "end_turn",
        "stop_sequence",
        "max_tokens",
        "refusal",
        "model_context_window_exceeded",
    }
)
UsageStatus = Literal["per_call", "incomplete", "inconsistent"]


class ClaudeCodeError(PlatformRuntimeError):
    """Only fixed diagnostic codes cross the transport boundary."""


@dataclass(frozen=True)
class ClaudeCodeLaunch:
    session_id: str
    model: str
    cli_version: str
    prompt: str = field(repr=False)

    def sdk_options(self) -> dict:
        return {
            "sessionId": self.session_id,
            "model": self.model,
            "systemPrompt": "Answer the supplied request using only the text provided in this session.",
            "tools": [],
            "allowedTools": [],
            "disallowedTools": ["*"],
            "mcpServers": {},
            "strictMcpConfig": True,
            "settingSources": [],
            "plugins": [],
            "agents": {},
            "hooks": {},
            "addDirs": [],
            "permissionMode": "dontAsk",
            "permissionPrompts": "none",
            "allowDangerouslySkipPermissions": False,
            "extraArgs": {"restricted": None, "disable-slash-commands": None},
            "settings": {"disableAllHooks": True},
            "enableFileCheckpointing": False,
            "persistSession": False,
            "includePartialMessages": True,
            "thinking": {"type": "disabled"},
            "maxTurns": 1,
        }

    def sdk_user_message(self) -> dict:
        return {
            "type": "user",
            "session_id": self.session_id,
            "parent_tool_use_id": None,
            "message": {
                "role": "user",
                "content": [{"type": "text", "text": self.prompt}],
            },
        }


class ClaudeCodeSession(Protocol):
    async def receive(self) -> dict | None:
        """Return a decoded SDK envelope or EOF; propagate task cancellation."""

    async def interrupt(self) -> None:
        """Request interruption of this isolated session."""

    async def aclose(self) -> None:
        """Release the transport and wait for any owned execution to stop."""


class ClaudeCodeTransport(Protocol):
    def open(self, launch: ClaudeCodeLaunch) -> ClaudeCodeSession:
        """Return a session handle without blocking; deliver startup through receive."""


@dataclass(frozen=True)
class ClaudeCallUsage:
    session_id: str
    message_id: str
    model: str
    usage: UnifiedUsage


@dataclass(frozen=True)
class ClaudeCodeResult:
    session_id: str
    text: str = field(repr=False)
    stop_reason: str
    usage_status: UsageStatus
    evidence: ClaudeCallUsage | None


def _object(value: object) -> dict:
    if not isinstance(value, dict):
        raise ClaudeCodeError("claude_invalid_frame")
    return value


def _text(value: object) -> str:
    if not isinstance(value, str):
        raise ClaudeCodeError("claude_invalid_frame")
    return value


def _bytes(value: str) -> int:
    try:
        return len(value.encode("utf-8"))
    except UnicodeEncodeError:
        raise ClaudeCodeError("claude_invalid_text") from None


def _usage_snapshot(value: object) -> tuple[dict[str, int], bool]:
    if value is None:
        return {}, True
    if not isinstance(value, dict):
        return {}, False
    # Server tools and fallback iterations may introduce charges outside the
    # single text-call identity. Do not silently turn them into token evidence.
    tool_counts = value.get("server_tool_use")
    if tool_counts is not None and (
        not isinstance(tool_counts, dict)
        or any(type(count) is not int or count != 0 for count in tool_counts.values())
    ):
        raise ClaudeCodeError("claude_unexpected_capability")
    snapshot = {key: value[key] for key in _USAGE_FIELDS if value.get(key) is not None}
    valid = all(type(n) is int and 0 <= n < 2**53 for n in snapshot.values())
    return (snapshot if valid else {}), (
        valid and value.get("iterations") in (None, [])
    )


class _Transcript:
    def __init__(self, launch: ClaudeCodeLaunch):
        self.launch = launch
        self.initialized = False
        self.requesting = False
        self.message_id = None
        self.stop_reason = None
        self.closed_call = False
        self.assistant_frames = 0
        self.assistant_blocks = 0
        self.assistant_stop = None
        self.assistant_counters: dict[str, int] = {}
        self.assistant_complete_usage = False
        self.pending_assistant: dict | None = None
        self.interim_assistant_usage = False
        self.interim_output_tokens = 0
        self.completed = False
        self.block: tuple[int, str] | None = None
        self.block_kinds: list[str] = []
        self.text_parts: list[list[str]] = []
        self.text_bytes = 0
        self.counters: dict[str, int] = {}
        self.final_output = False
        self.valid_usage = True
        self.evidence: ClaudeCallUsage | None = None

    def accept(self, frame: dict) -> str:
        if frame.get("session_id") != self.launch.session_id:
            raise ClaudeCodeError("claude_session_mismatch")
        if (
            frame.get("parent_tool_use_id") is not None
            or frame.get("agent_id") is not None
            or frame.get("parent_agent_id") is not None
        ):
            raise ClaudeCodeError("claude_unexpected_capability")
        if self.completed:
            raise ClaudeCodeError("claude_trailing_frame")
        kind = frame.get("type")
        if kind in ("stream_event", "assistant") and "parent_tool_use_id" not in frame:
            raise ClaudeCodeError("claude_invalid_frame")
        if not self.initialized:
            self._initialize(frame)
        elif (
            kind == "system"
            and frame.get("subtype") == "status"
            and frame.get("status") == "requesting"
            and not self.requesting
            and self.message_id is None
        ):
            self.requesting = True
        elif kind == "stream_event":
            return self._event(_object(frame.get("event")))
        elif kind == "assistant":
            if self.block is None:
                self._assistant(frame)
            elif self.pending_assistant is None:
                self.pending_assistant = frame
            else:
                raise ClaudeCodeError("claude_call_mismatch")
        elif kind == "result":
            self._result(frame)
        else:
            # Control requests, input replay, local commands, tool telemetry and
            # newly introduced envelope types cannot gain authority here.
            raise ClaudeCodeError("claude_unexpected_frame")
        return ""

    def _initialize(self, frame: dict) -> None:
        if frame.get("type") != "system" or frame.get("subtype") != "init":
            raise ClaudeCodeError("claude_init_required")
        if (
            frame.get("model") != self.launch.model
            or frame.get("claude_code_version") != self.launch.cli_version
        ):
            raise ClaudeCodeError("claude_launch_mismatch")
        plugins, agents = frame.get("plugins"), frame.get("agents", [])
        # The pinned CLI advertises its built-in inventory in safe mode even
        # when all tools, commands and MCP servers are disabled.
        inert_inventory = (
            (plugins == [] and agents == [])
            or (
                self.launch.cli_version == _PINNED_TEXT_CLI
                and plugins == _PINNED_TEXT_PLUGINS
                and agents == _PINNED_TEXT_AGENTS
            )
        )
        if (
            frame.get("permissionMode") != "dontAsk"
            or any(
                frame.get(key) != []
                for key in (
                    "tools",
                    "mcp_servers",
                    "slash_commands",
                    "skills",
                )
            )
            or not inert_inventory
        ):
            raise ClaudeCodeError("claude_unexpected_capability")
        self.initialized = True

    def _append_text(self, value: object) -> str:
        text = _text(value)
        self.text_bytes += _bytes(text)
        if self.text_bytes > _MAX_TEXT:
            raise ClaudeCodeError("claude_output_too_large")
        if text:
            self.text_parts[-1].append(text)
        return text

    def _record_usage(self, value: object) -> dict[str, int]:
        snapshot, valid = _usage_snapshot(value)
        if not valid or any(
            counter < self.counters.get(key, 0) for key, counter in snapshot.items()
        ):
            self.valid_usage = False
        self.counters.update(snapshot)
        return snapshot

    def _event(self, event: dict) -> str:
        kind = event.get("type")
        if kind == "ping":
            return ""
        if self.closed_call:
            raise ClaudeCodeError("claude_unexpected_call")
        if kind == "message_start":
            message = _object(event.get("message"))
            message_id = _text(message.get("id"))
            if self.message_id is not None or not _MESSAGE.fullmatch(message_id):
                raise ClaudeCodeError("claude_unexpected_call")
            if (
                message.get("type") != "message"
                or message.get("role") != "assistant"
                or message.get("model") != self.launch.model
                or message.get("content") != []
                or message.get("stop_reason") is not None
            ):
                raise ClaudeCodeError("claude_call_mismatch")
            self.message_id = message_id
            self._record_usage(message.get("usage"))
            return ""
        if self.message_id is None:
            raise ClaudeCodeError("claude_unexpected_call")
        if kind in ("content_block_start", "content_block_delta", "content_block_stop"):
            return self._content(kind, event)
        if self.block is not None:
            raise ClaudeCodeError("claude_invalid_stream_order")
        if kind == "message_delta":
            stop = _object(event.get("delta")).get("stop_reason")
            if stop is not None:
                if (
                    not isinstance(stop, str)
                    or stop not in _STOP_REASONS
                    or self.stop_reason not in (None, stop)
                ):
                    raise ClaudeCodeError("claude_unexpected_stop")
                self.stop_reason = stop
            snapshot = self._record_usage(event.get("usage"))
            if self.stop_reason is not None and "output_tokens" in snapshot:
                self.final_output = True
        elif kind == "message_stop" and self.stop_reason is not None:
            self.closed_call = True
        else:
            raise ClaudeCodeError("claude_unexpected_stream_event")
        return ""

    def _content(self, kind: str, event: dict) -> str:
        index = event.get("index")
        if type(index) is not int or self.stop_reason is not None:
            raise ClaudeCodeError("claude_invalid_stream_order")
        if kind == "content_block_start":
            content = _object(event.get("content_block"))
            block_kind = content.get("type")
            if block_kind not in ("text", "thinking", "redacted_thinking"):
                raise ClaudeCodeError("claude_unexpected_capability")
            if (
                self.block is not None
                or index != len(self.block_kinds)
                or index >= _MAX_BLOCKS
            ):
                raise ClaudeCodeError("claude_invalid_stream_order")
            self.block = index, block_kind
            self.block_kinds.append(block_kind)
            self.text_parts.append([])
            if block_kind == "text":
                return self._append_text(content.get("text"))
            _text(content.get("thinking" if block_kind == "thinking" else "data"))
            return ""
        if self.block is None or self.block[0] != index:
            raise ClaudeCodeError("claude_invalid_stream_order")
        if kind == "content_block_stop":
            self.block = None
            if self.pending_assistant is not None:
                assistant, self.pending_assistant = self.pending_assistant, None
                self._assistant(assistant, interim=True)
            return ""
        delta = _object(event.get("delta"))
        if self.block[1] == "text" and delta.get("type") == "text_delta":
            return self._append_text(delta.get("text"))
        if self.block[1] == "thinking" and delta.get("type") in (
            "thinking_delta",
            "signature_delta",
        ):
            _text(
                delta.get(
                    "thinking" if delta["type"] == "thinking_delta" else "signature"
                )
            )
            return ""
        raise ClaudeCodeError("claude_unexpected_capability")

    def _assistant(self, frame: dict, *, interim: bool = False) -> None:
        if (
            self.message_id is None
            or frame.get("supersedes")
            or frame.get("resume_reason")
        ):
            raise ClaudeCodeError("claude_unexpected_call")
        if frame.get("error") or frame.get("aborted"):
            raise ClaudeCodeError("claude_provider_failed")
        if (
            frame.get("context_usage") is not None
            or frame.get("usage_report") is not None
        ):
            raise ClaudeCodeError("claude_unexpected_capability")
        message = _object(frame.get("message"))
        if (
            message.get("id") != self.message_id
            or message.get("type") != "message"
            or message.get("model") != self.launch.model
            or message.get("role") != "assistant"
        ):
            raise ClaudeCodeError("claude_call_mismatch")
        stop = message.get("stop_reason")
        if stop is not None:
            if (
                not isinstance(stop, str)
                or stop not in _STOP_REASONS
                or self.assistant_stop not in (None, stop)
            ):
                raise ClaudeCodeError("claude_call_mismatch")
            self.assistant_stop = stop
        content = message.get("content")
        if not isinstance(content, list) or (
            not content and (self.block_kinds or self.assistant_frames)
        ):
            raise ClaudeCodeError("claude_call_mismatch")
        start = self.assistant_blocks
        end = start + len(content)
        if end > len(self.block_kinds) - (self.block is not None):
            raise ClaudeCodeError("claude_call_mismatch")
        for raw, kind, parts in zip(
            content,
            self.block_kinds[start:end],
            self.text_parts[start:end],
            strict=True,
        ):
            block = _object(raw)
            if block.get("type") != kind or (
                kind == "text" and block.get("text") != "".join(parts)
            ):
                raise ClaudeCodeError("claude_call_mismatch")
        snapshot, valid = _usage_snapshot(message.get("usage"))
        if interim:
            # The native CLI can assemble the current content partition before
            # emitting its stream close or the final output-token counter.
            self.interim_assistant_usage |= all(key in snapshot for key in _USAGE_FIELDS)
            self.interim_output_tokens = max(
                self.interim_output_tokens, snapshot.pop("output_tokens", 0)
            )
        previous = self.assistant_counters
        if not valid or any(
            snapshot[key] != previous[key] for key in snapshot.keys() & previous.keys()
        ):
            self.valid_usage = False
        self.assistant_complete_usage |= len(snapshot) == len(_USAGE_FIELDS)
        self.assistant_counters.update(snapshot)
        self.assistant_blocks = end
        self.assistant_frames += 1

    def _result(self, frame: dict) -> None:
        if frame.get("permission_denials") != [] or any(
            frame.get(key) is not None
            for key in (
                "deferred_tool_use",
                "local_command",
                "resume_reason",
                "structured_output",
            )
        ):
            raise ClaudeCodeError("claude_unexpected_capability")
        if frame.get("subtype") != "success" or frame.get("is_error") is not False:
            raise ClaudeCodeError("claude_provider_failed")
        if (
            self.message_id is None
            or not self.closed_call
            or not self.assistant_frames
            or self.assistant_blocks != len(self.block_kinds)
            or type(frame.get("num_turns")) is not int
            or frame["num_turns"] != 1
            or frame.get("stop_reason") != self.stop_reason
            or self.assistant_stop not in (None, self.stop_reason)
            or not isinstance(frame.get("result"), str)
        ):
            raise ClaudeCodeError("claude_call_mismatch")
        snapshot = self.assistant_counters
        if any(
            snapshot[key] != self.counters[key]
            for key in snapshot.keys() & self.counters.keys()
            if key != "output_tokens" or self.final_output
        ):
            self.valid_usage = False
        if self.final_output and self.interim_output_tokens > self.counters["output_tokens"]:
            self.valid_usage = False
        if (
            self.valid_usage
            and self.final_output
            and (self.assistant_complete_usage or self.interim_assistant_usage)
            and len(self.counters) == len(_USAGE_FIELDS)
        ):
            self.evidence = ClaudeCallUsage(
                self.launch.session_id,
                self.message_id,
                self.launch.model,
                usage_from_mapping(self.counters),
            )
        self.completed = True

    def finish(self) -> ClaudeCodeResult:
        if not self.completed or self.stop_reason is None:
            raise ClaudeCodeError("claude_incomplete_stream")
        return ClaudeCodeResult(
            self.launch.session_id,
            "".join(part for parts in self.text_parts for part in parts),
            self.stop_reason,
            "per_call"
            if self.evidence
            else "incomplete"
            if self.valid_usage
            else "inconsistent",
            self.evidence,
        )


class ClaudeCodeAdapter:
    def __init__(
        self,
        transport: ClaudeCodeTransport,
        *,
        model: str,
        cli_version: str,
        read_idle_seconds: float | None,
    ):
        if not _MODEL.fullmatch(model):
            raise ValueError("Expected a Claude model identifier")
        if (
            not _CLI_VERSION.fullmatch(cli_version)
            or tuple(map(int, cli_version.split("."))) < _MIN_CLI_VERSION
        ):
            raise ValueError("Expected a supported Claude Code version")
        if read_idle_seconds is not None and (
            not math.isfinite(read_idle_seconds) or read_idle_seconds <= 0
        ):
            raise ValueError("Expected a finite read-inactivity interval")
        self._transport = transport
        self._model = model
        self._cli_version = cli_version
        self._read_idle = read_idle_seconds

    async def run(
        self,
        prompt: str,
        *,
        on_text: Callable[[str], Awaitable[None]] | None = None,
        on_session: Callable[[str], Awaitable[None]] | None = None,
        cancel_event: asyncio.Event | None = None,
        session_id: UUID | None = None,
    ) -> ClaudeCodeResult:
        if cancel_event is not None and cancel_event.is_set():
            raise asyncio.CancelledError
        if (
            not isinstance(prompt, str)
            or not prompt.strip()
            or _bytes(prompt) > _MAX_PROMPT
        ):
            raise ClaudeCodeError("claude_invalid_prompt")
        if session_id is not None and (
            not isinstance(session_id, UUID) or session_id.version != 4
        ):
            raise ClaudeCodeError("claude_invalid_session")
        launch = ClaudeCodeLaunch(
            str(session_id or uuid4()), self._model, self._cli_version, prompt
        )
        try:
            session = self._transport.open(launch)
        except Exception:
            raise ClaudeCodeError("claude_transport_failed") from None
        execution = asyncio.create_task(
            self._consume(session, launch, on_text, on_session)
        )
        cancellation = (
            asyncio.create_task(cancel_event.wait())
            if cancel_event is not None
            else None
        )
        try:
            if cancellation is not None:
                await asyncio.wait(
                    (execution, cancellation), return_when=asyncio.FIRST_COMPLETED
                )
                if cancel_event.is_set():
                    raise asyncio.CancelledError
            result = await execution
        except BaseException as failure:
            try:
                await self._close(session, execution, cancellation, interrupt=True)
            except ClaudeCodeError:
                failure.add_note("claude_cleanup_failed")
            raise
        else:
            await self._close(session, execution, cancellation, interrupt=False)
            return result

    async def _consume(
        self,
        session: ClaudeCodeSession,
        launch: ClaudeCodeLaunch,
        on_text: Callable[[str], Awaitable[None]] | None,
        on_session: Callable[[str], Awaitable[None]] | None,
    ) -> ClaudeCodeResult:
        transcript = _Transcript(launch)
        while True:
            try:
                async with asyncio.timeout(self._read_idle):
                    frame = await session.receive()
            except TimeoutError:
                raise ClaudeCodeError("claude_stream_idle") from None
            except ClaudeCodeError:
                raise
            except Exception:
                raise ClaudeCodeError("claude_transport_failed") from None
            if frame is None:
                return transcript.finish()
            initialized = transcript.initialized
            text = transcript.accept(_object(frame))
            if not initialized and on_session is not None:
                await on_session(launch.session_id)
            if text and on_text is not None:
                await on_text(text)

    @staticmethod
    async def _close(
        session: ClaudeCodeSession,
        execution: asyncio.Task[ClaudeCodeResult],
        cancellation: asyncio.Task[bool] | None,
        *,
        interrupt: bool,
    ) -> None:
        tasks = [execution] if cancellation is None else [execution, cancellation]
        for task in tasks:
            if not task.done():
                task.cancel()

        async def close() -> None:
            try:
                if interrupt:
                    await session.interrupt()
            finally:
                try:
                    await asyncio.gather(*tasks, return_exceptions=True)
                finally:
                    await session.aclose()

        cleanup = asyncio.create_task(close())
        cancelled = False
        while not cleanup.done():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                cancelled = True
            except Exception:
                break
        if cancelled:
            if not cleanup.cancelled():
                cleanup.exception()
            raise asyncio.CancelledError
        try:
            cleanup.result()
        except Exception:
            raise ClaudeCodeError("claude_cleanup_failed") from None
