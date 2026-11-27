import asyncio
from copy import deepcopy
from uuid import UUID

import pytest

from backend.services.claude_code_contract import ClaudeCodeAdapter, ClaudeCodeError

MODEL = "claude-sonnet-4-6"
VERSION = "2.1.324"
MESSAGE_ID = "msg_fixtureSingleCall01"
INITIAL_USAGE = {
    "input_tokens": 19,
    "output_tokens": 0,
    "cache_read_input_tokens": 4,
    "cache_creation_input_tokens": 0,
}
FINAL_USAGE = INITIAL_USAGE | {"output_tokens": 9}


def transcript(launch):
    session = {"session_id": launch.session_id}
    root = session | {"parent_tool_use_id": None}
    message = {"id": MESSAGE_ID, "type": "message", "model": MODEL, "role": "assistant"}

    def event(kind, **fields):
        return root | {"type": "stream_event", "event": {"type": kind, **fields}}

    def assistant(text, stop=None):
        return root | {
            "type": "assistant",
            "message": message
            | {
                "content": [{"type": "text", "text": text}],
                "stop_reason": stop,
                "usage": dict(FINAL_USAGE),
            },
        }

    return [
        session
        | {
            "type": "system",
            "subtype": "init",
            "model": MODEL,
            "claude_code_version": VERSION,
            "permissionMode": "dontAsk",
            "tools": [],
            "mcp_servers": [],
            "slash_commands": [],
            "skills": [],
            "plugins": [],
        },
        event(
            "message_start",
            message=message
            | {"content": [], "stop_reason": None, "usage": dict(INITIAL_USAGE)},
        ),
        event(
            "content_block_start",
            index=0,
            content_block={"type": "text", "text": "Hello "},
        ),
        event(
            "content_block_delta", index=0, delta={"type": "text_delta", "text": "世界"}
        ),
        event("content_block_stop", index=0),
        assistant("Hello 世界"),  # A partition may be sent before message_stop.
        event(
            "content_block_start", index=1, content_block={"type": "text", "text": "!"}
        ),
        event("content_block_stop", index=1),
        event("message_delta", delta={"stop_reason": None}, usage={"output_tokens": 5}),
        event(
            "message_delta",
            delta={"stop_reason": "end_turn"},
            usage={"output_tokens": 9},
        ),
        event("message_stop"),
        assistant("!", "end_turn"),
        session
        | {
            "type": "result",
            "subtype": "success",
            "num_turns": 1,
            "is_error": False,
            "stop_reason": "end_turn",
            "permission_denials": [],
            "result": "Untrusted summary field",
            "usage": {"input_tokens": 9000, "output_tokens": 10000},
            "total_cost_usd": 4242,
            "modelUsage": {MODEL: {"costUSD": 4242}},
        },
    ]


class FixtureSession:
    def __init__(
        self, frames, *, pace=0, park_after=None, receive_error=None, close_error=None
    ):
        self.frames = iter(frames)
        self.pace = pace
        self.park_after = park_after
        self.receive_error = receive_error
        self.close_error = close_error
        self.received = 0
        self.lifecycle = []
        self.parked = asyncio.Event()

    async def receive(self):
        if self.received == self.park_after:
            self.parked.set()
            await asyncio.Future()
        if self.receive_error:
            raise self.receive_error
        if self.pace:
            await asyncio.sleep(self.pace)
        self.received += 1
        return next(self.frames, None)

    async def interrupt(self):
        self.lifecycle.append("interrupt")

    async def aclose(self):
        self.lifecycle.append("close")
        if self.close_error:
            raise self.close_error


class FixtureTransport:
    def __init__(self, change=None, **session_options):
        self.change = change
        self.session_options = session_options
        self.launches = []
        self.sessions = []
        self.opened = asyncio.Event()

    def open(self, launch):
        frames = transcript(launch)
        if self.change:
            self.change(frames)
        session = FixtureSession(frames, **self.session_options)
        self.launches.append(launch)
        self.sessions.append(session)
        self.opened.set()
        return session


def adapter(transport, *, idle=1):
    return ClaudeCodeAdapter(
        transport, model=MODEL, cli_version=VERSION, read_idle_seconds=idle
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("custom_plugin", [False, True])
async def test_pinned_safe_mode_accepts_only_the_builtin_inventory(custom_plugin):
    def advertise(frames):
        frames[0]["claude_code_version"] = "2.1.328"
        frames[0]["agents"] = ["claude", "Explore", "general-purpose", "Plan"]
        frames[0]["plugins"] = [
            {"name": name, "path": "builtin", "source": f"{name}@builtin"}
            for name in ("cc-plugin-agents-md", "cc-plugin-privacy", "cc-plugin-plugin-authoring")
        ]
        if custom_plugin:
            frames[0]["plugins"][0]["path"] = "/workspace/plugin"

    native = ClaudeCodeAdapter(
        FixtureTransport(advertise),
        model=MODEL,
        cli_version="2.1.328",
        read_idle_seconds=1,
    )
    if custom_plugin:
        with pytest.raises(ClaudeCodeError, match="claude_unexpected_capability"):
            await native.run("text")
    else:
        assert (await native.run("text")).text == "Hello 世界!"


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["requesting", "compacting"])
async def test_only_the_native_request_start_status_is_inert(status):
    def notify(frames):
        frames.insert(1, {
            "type": "system", "subtype": "status", "status": status,
            "session_id": frames[0]["session_id"],
        })

    if status == "requesting":
        assert (await adapter(FixtureTransport(notify)).run("text")).text
    else:
        with pytest.raises(ClaudeCodeError, match="claude_unexpected_frame"):
            await adapter(FixtureTransport(notify)).run("text")


@pytest.mark.asyncio
async def test_official_sdk_single_call_partitions_and_untrusted_totals():
    transport = FixtureTransport()
    deltas = []

    async def text(delta):
        deltas.append(delta)

    result = await adapter(transport).run("/compact stays plain text", on_text=text)
    launch = transport.launches[0]
    assert str(UUID(launch.session_id)) == result.session_id == launch.session_id
    assert result.text == "Hello 世界!" and deltas == ["Hello ", "世界", "!"]
    assert result.stop_reason == "end_turn"
    assert result.usage_status == "per_call"
    assert result.evidence.session_id == launch.session_id
    assert result.evidence.message_id == MESSAGE_ID
    assert result.evidence.model == MODEL
    assert result.evidence.usage.raw_usage == FINAL_USAGE
    assert result.evidence.usage.input_tokens == 19
    assert result.evidence.usage.output_tokens == 9
    assert result.evidence.usage.cache_read_tokens == 4
    assert result.evidence.usage.cache_creation_tokens == 0
    assert transport.sessions[0].lifecycle == ["close"]

    options = launch.sdk_options()
    assert options == {
        "sessionId": launch.session_id,
        "model": MODEL,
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
    options["tools"].append("Unknown")
    assert launch.sdk_options()["tools"] == []
    assert launch.sdk_user_message()["message"]["content"] == [
        {"type": "text", "text": "/compact stays plain text"}
    ]
    assert "/compact" not in repr(launch)
    assert result.text not in repr(result)


@pytest.mark.asyncio
async def test_reasoning_events_and_signatures_do_not_appear_in_transcript_or_usage():
    def change(frames):
        frames[2]["event"]["content_block"] = {"type": "thinking", "thinking": ""}
        frames[3]["event"]["delta"] = {
            "type": "thinking_delta",
            "thinking": "Private deliberation",
        }
        frames[5]["message"]["content"] = [
            {
                "type": "thinking",
                "thinking": "Private deliberation",
                "signature": "internal-signature",
            }
        ]
        frames.insert(
            4,
            frames[3]
            | {
                "event": {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {
                        "type": "signature_delta",
                        "signature": "internal-signature",
                    },
                }
            },
        )

    emitted = []

    async def observe(text):
        emitted.append(text)

    result = await adapter(FixtureTransport(change)).run(
        "Please respond", on_text=observe
    )
    assert result.text == "!" and emitted == ["!"]
    assert result.evidence.usage.raw_usage == FINAL_USAGE
    assert "internal-signature" not in repr(result)


@pytest.mark.asyncio
@pytest.mark.parametrize("mismatch", [False, True])
async def test_early_native_assistant_partitions_match_closed_blocks(mismatch):
    def move_partitions(frames):
        second = frames.pop(11)
        first = frames.pop(5)
        for item in (first, second):
            item["message"]["stop_reason"] = None
            item["message"]["usage"]["output_tokens"] = 0
        if mismatch:
            first["message"]["content"][0]["text"] = "different"
        frames.insert(6, second)
        frames.insert(4, first)

    native = adapter(FixtureTransport(move_partitions))
    if mismatch:
        with pytest.raises(ClaudeCodeError, match="claude_call_mismatch"):
            await native.run("text")
    else:
        result = await native.run("text")
        assert result.text == "Hello 世界!"
        assert result.evidence.usage.raw_usage == FINAL_USAGE


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode",
    [
        "aggregate",
        "partial",
        "missing_final_output",
        "regression",
        "disagreement",
        "wrong_type",
        "iterations",
    ],
)
async def test_partial_mismatched_or_synthetic_evidence_is_not_trusted(mode):
    def change(frames):
        if mode == "aggregate":
            frames[1]["event"]["message"].pop("usage")
            frames[5]["message"].pop("usage")
            frames[11]["message"].pop("usage")
        if mode == "partial":
            frames[1]["event"]["message"]["usage"].pop("cache_read_input_tokens")
            for index in (5, 11):
                frames[index]["message"]["usage"].pop("cache_read_input_tokens")
        if mode == "missing_final_output":
            frames[9]["event"].pop("usage")
        if mode == "regression":
            frames[8]["event"]["usage"]["output_tokens"] = 10
        if mode == "disagreement":
            frames[11]["message"]["usage"]["input_tokens"] = 25
        if mode == "wrong_type":
            frames[9]["event"]["usage"]["output_tokens"] = True
        if mode == "iterations":
            frames[11]["message"]["usage"]["iterations"] = [{"type": "message"}]

    result = await adapter(FixtureTransport(change)).run("Please respond")
    assert result.text == "Hello 世界!"
    assert result.evidence is None
    assert result.usage_status == (
        "incomplete"
        if mode in {"aggregate", "partial", "missing_final_output"}
        else "inconsistent"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("index", "key", "value", "error"),
    [
        (0, "tools", ["Read"], "unexpected_capability"),
        (0, "mcp_servers", [{"name": "repo-private"}], "unexpected_capability"),
        (0, "agents", ["repo-hidden-agent"], "unexpected_capability"),
        (0, "skills", ["private-skill"], "unexpected_capability"),
        (0, "plugins", [{"name": "unadmitted"}], "unexpected_capability"),
        (0, "slash_commands", ["project-command"], "unexpected_capability"),
        (0, "permissionMode", "bypassPermissions", "unexpected_capability"),
        (0, "claude_code_version", "0.0.1", "launch_mismatch"),
        (0, "model", "different-model", "launch_mismatch"),
        (1, "session_id", "different-session", "session_mismatch"),
        (4, "agent_id", "child-agent", "unexpected_capability"),
        (5, "parent_tool_use_id", "child-run", "unexpected_capability"),
        (5, "type", "control_request", "unexpected_frame"),
        (5, "type", "user", "unexpected_frame"),
        (
            7,
            "event",
            {
                "type": "content_block_start",
                "index": 2,
                "content_block": {"type": "tool_use", "name": "Unknown"},
            },
            "unexpected_capability",
        ),
        (
            7,
            "event",
            {"type": "content_block_stop", "index": 3},
            "invalid_stream_order",
        ),
        (
            8,
            "event",
            {
                "type": "message_delta",
                "delta": {},
                "usage": {"server_tool_use": {"web_search_requests": 1}},
            },
            "unexpected_capability",
        ),
        (12, "deferred_tool_use", {"name": "Unknown"}, "unexpected_capability"),
        (12, "local_command", "/compact", "unexpected_capability"),
        (12, "num_turns", 2, "call_mismatch"),
        (12, "session_id", "different-session", "session_mismatch"),
    ],
)
async def test_rejects_cross_session_elevated_or_unrecognized_frames(
    index, key, value, error
):
    def change(frames):
        frames[index][key] = value

    transport = FixtureTransport(change)
    with pytest.raises(ClaudeCodeError, match=f"^claude_{error}$"):
        await adapter(transport).run("Please respond")
    assert transport.sessions[0].lifecycle == ["interrupt", "close"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode", ["different_id", "replayed_message", "trailing_result", "early_end"]
)
async def test_requires_one_call_and_terminal_result_before_eof(mode):
    def change(frames):
        if mode == "different_id":
            frames[5]["message"]["id"] = "msg_wrongCall"
        if mode == "replayed_message":
            frames.insert(2, deepcopy(frames[1]))
        if mode == "trailing_result":
            frames.append(deepcopy(frames[-1]))
        if mode == "early_end":
            frames.pop()

    transport = FixtureTransport(change)
    with pytest.raises(
        ClaudeCodeError,
        match="claude_(call_mismatch|unexpected_call|trailing_frame|incomplete_stream)",
    ):
        await adapter(transport).run("Please respond")
    assert transport.sessions[0].lifecycle == ["interrupt", "close"]


@pytest.mark.asyncio
async def test_active_stream_runs_longer_than_single_read_idle_interval():
    transport = FixtureTransport(pace=0.02)
    idle = 0.16
    start = asyncio.get_running_loop().time()
    assert (
        await adapter(transport, idle=idle).run("Please respond")
    ).usage_status == "per_call"
    assert asyncio.get_running_loop().time() - start > idle


@pytest.mark.asyncio
async def test_stream_idle_after_partial_text_interrupts_and_closes():
    transport = FixtureTransport(park_after=4)
    with pytest.raises(ClaudeCodeError, match="^claude_stream_idle$"):
        await adapter(transport, idle=0.02).run("Please respond")
    assert transport.sessions[0].lifecycle == ["interrupt", "close"]


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_directly", [False, True])
async def test_cancellation_while_reading_stops_only_its_owned_session(cancel_directly):
    transport = FixtureTransport(park_after=3)
    stop = asyncio.Event()
    task = asyncio.create_task(
        adapter(transport).run("Please respond", cancel_event=stop)
    )
    await transport.opened.wait()
    await transport.sessions[0].parked.wait()
    if cancel_directly:
        task.cancel()
    else:
        stop.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert transport.sessions[0].lifecycle == ["interrupt", "close"]


@pytest.mark.asyncio
async def test_cancelled_before_start_and_while_text_callback_is_waiting():
    transport = FixtureTransport()
    stop = asyncio.Event()
    stop.set()
    with pytest.raises(asyncio.CancelledError):
        await adapter(transport).run("Please respond", cancel_event=stop)
    assert not transport.sessions

    stop.clear()
    seen = asyncio.Event()

    async def slow_sink(_delta):
        seen.set()
        await asyncio.Future()

    task = asyncio.create_task(
        adapter(transport).run("Please respond", cancel_event=stop, on_text=slow_sink)
    )
    await seen.wait()
    stop.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert transport.sessions[0].lifecycle == ["interrupt", "close"]


@pytest.mark.asyncio
async def test_repeated_task_cancel_does_not_cancel_transport_cleanup():
    transport = FixtureTransport(park_after=0)
    task = asyncio.create_task(adapter(transport).run("Please respond"))
    await transport.opened.wait()
    session = transport.sessions[0]
    await session.parked.wait()
    close_started = asyncio.Event()
    release_close = asyncio.Event()
    old_close = session.aclose

    async def close():
        close_started.set()
        await release_close.wait()
        await old_close()

    session.aclose = close
    task.cancel()
    await close_started.wait()
    task.cancel()
    await asyncio.sleep(0)
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done()
    release_close.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert session.lifecycle == ["interrupt", "close"]


@pytest.mark.asyncio
async def test_transport_failure_and_cleanup_failure_do_not_echo_sensitive_diagnostics():
    transport = FixtureTransport(
        receive_error=OSError("raw external transport detail"),
        close_error=OSError("raw external cleanup detail"),
    )
    with pytest.raises(ClaudeCodeError, match="^claude_transport_failed") as error:
        await adapter(transport).run("private prompt")
    assert str(error.value) == "claude_transport_failed"
    assert error.value.__notes__ == ["claude_cleanup_failed"]
    assert transport.sessions[0].lifecycle == ["interrupt", "close"]


@pytest.mark.asyncio
async def test_a_replayed_envelope_from_another_concurrent_session_is_rejected():
    captured = []

    def swap(frames):
        if captured:
            frames[1] = captured[0]
        else:
            captured.append(deepcopy(frames[1]))

    transport = FixtureTransport(swap, pace=0.001)
    good, bad = await asyncio.gather(
        adapter(transport).run("First"),
        adapter(transport).run("Second"),
        return_exceptions=True,
    )
    assert good.evidence.session_id == transport.launches[0].session_id
    assert str(bad) == "claude_session_mismatch"
    assert transport.launches[0].session_id != transport.launches[1].session_id
    assert [session.lifecycle for session in transport.sessions] == [
        ["close"],
        ["interrupt", "close"],
    ]
