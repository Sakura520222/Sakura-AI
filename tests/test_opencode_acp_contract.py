import asyncio
import json
from uuid import uuid4

import pytest

from backend.services.opencode_acp_contract import (
    OpenCodeAdapter,
    OpenCodeError,
    OpenCodeLaunch,
)
from sandboxer.src.sakura_ai_sandboxer.opencode_profile import (
    OPENCODE_RELAY_MODEL,
    OpenCodeProviderRelay,
)

MODEL = "fixture/example-model"
SESSION = "ses_fixture_same"


def update(kind, *, session=SESSION, **fields):
    return {
        "jsonrpc": "2.0",
        "method": "session/update",
        "params": {"sessionId": session, "update": {"sessionUpdate": kind, **fields}},
    }


def chunk(role, identity, text, *, session=SESSION):
    return update(
        f"{role}_message_chunk",
        session=session,
        messageId=identity,
        content={"type": "text", "text": text},
    )


class FixtureTransport:
    def __init__(self, *, pace=0):
        self.pace = pace
        self.mode = "normal"
        self.history = []
        self.opens = []
        self.connections = []
        self.partial = asyncio.Event()

    def open(self, launch):
        self.opens.append(launch)
        connection = FixtureConnection(launch, self)
        self.connections.append(connection)
        return connection


class FixtureConnection:
    def __init__(self, launch, source):
        self.source = source
        self.isolation_id = (
            uuid4() if source.mode == "different_owner" else launch.isolation_id
        )
        self.calls = []
        self.frames = asyncio.Queue()
        self.closed = False
        self.prompt_id = None

    def enqueue(self, *frames):
        for frame in frames:
            self.frames.put_nowait(frame)

    async def send(self, frame):
        self.calls.append(frame)
        method = frame.get("method")
        mode = self.source.mode
        message = frame.get("params", {})

        def reply(**result):
            self.enqueue({"jsonrpc": "2.0", "id": frame["id"], "result": result})

        if method == "initialize":
            if mode == "stall_init":
                self.source.partial.set()
                return
            assert message == {
                "protocolVersion": 1,
                "clientCapabilities": {
                    "fs": {"readTextFile": False, "writeTextFile": False},
                    "terminal": False,
                },
            }
            reply(
                protocolVersion=2 if mode == "different_protocol" else 1,
                agentInfo={
                    "name": "OpenCode",
                    "version": "2.0.0" if mode == "different_version" else "1.19.6",
                },
                agentCapabilities={
                    "loadSession": mode not in {"no_load", "native_no_load"},
                    "mcpCapabilities": {"http": True, "sse": True},
                },
                authMethods=[{"id": "opencode-login", "name": "Login with opencode"}],
            )
        if method in ("session/new", "session/load"):
            assert message == (
                {"cwd": "/workspace", "mcpServers": []}
                | ({"sessionId": SESSION} if method == "session/load" else {})
            )
            commands = [{"name": "init"}, {"name": "review"}, {"name": "compact"}]
            if mode.startswith("native_"):
                commands.append({"name": "customize-opencode"})
            if mode == "unknown_command":
                commands.append({"name": "repo-private"})
            self.enqueue(
                update(
                    "available_commands_update",
                    session="ses_wrong" if mode == "early_wrong_session" else SESSION,
                    availableCommands=commands,
                )
            )
            options = [
                {
                    "type": "select",
                    "id": "model",
                    "currentValue": MODEL
                    if mode != "model_changed"
                    else "fixture/wrong",
                },
                {
                    "type": "select",
                    "id": "mode",
                    "currentValue": "sakura-text"
                    if mode != "mode_changed"
                    else "build",
                },
            ]
            if method == "session/load":
                for index, (role, identity, text) in enumerate(self.source.history):
                    if index == 0 and mode == "replay_empty":
                        break
                    if index == 0 and mode in {
                        "replay_changed",
                        "native_replay_changed",
                    }:
                        text += " altered"
                    if index == 0 and mode == "replay_id_changed":
                        identity = "msg_other"
                    session = "ses_other" if mode == "replay_wrong_session" else SESSION
                    self.enqueue(
                        chunk(role, identity, text[:2], session=session),
                        chunk(role, identity, text[2:], session=session),
                    )
                reply(configOptions=options)
            else:
                reply(sessionId=SESSION, configOptions=options)
        if method == "session/prompt":
            assert (
                message.keys() == {"sessionId", "prompt"}
                and message["sessionId"] == SESSION
            )
            assert len(message["prompt"]) == 1 and message["prompt"][0].keys() == {
                "type",
                "text",
            }
            assert message["prompt"][0]["type"] == "text"
            prompt = message["prompt"][0]["text"]
            self.prompt_id = frame["id"]
            counter = len(self.source.history) + 1
            user_id, answer_id = f"msg_user{counter}", f"msg_answer{counter}"
            if mode == "foreign_update":
                self.enqueue(
                    chunk("agent", answer_id, "Wrong scope", session="ses_wrong")
                )
                return
            if mode == "unknown_tool":
                self.enqueue(
                    update("tool_call", toolCallId="unknown", title="Opaque tool")
                )
                return
            if mode == "config_update":
                self.enqueue(update("config_option_update", configOptions=[]))
                return
            if mode == "child":
                self.enqueue(
                    update(
                        "agent_message_chunk",
                        messageId=answer_id,
                        content={"type": "text", "text": "Child"},
                        _meta={"opencode/child-session": {"id": "ses_child"}},
                    )
                )
                return
            if mode in {"permission", "filesystem"}:
                self.enqueue(
                    {
                        "jsonrpc": "2.0",
                        "id": "peer-control",
                        "method": "session/request_permission"
                        if mode == "permission"
                        else "fs/read_text_file",
                        "params": {"sessionId": SESSION, "path": "/opaque/private"},
                    }
                )
                return
            if mode == "resource":
                self.enqueue(
                    update(
                        "agent_message_chunk",
                        messageId=answer_id,
                        content={"type": "resource_link", "uri": "file:///private.txt"},
                    )
                )
                return
            if mode == "multiple_assistants":
                self.enqueue(
                    chunk("agent", answer_id, "First"),
                    chunk("agent", "msg_unrelated", "Second"),
                )
                return
            if mode in {"cancel", "cancel_rpc", "cancel_disconnect", "stall_prompt"}:
                self.enqueue(chunk("agent", answer_id, "Partial"))
                return
            answer = f"Reply to {prompt} 世界"
            self.source.history.extend(
                [("user", user_id, prompt), ("agent", answer_id, answer)]
            )
            self.enqueue(
                update(
                    "agent_thought_chunk",
                    messageId="prt_thought",
                    content={"type": "text", "text": "Private reasoning"},
                ),
                chunk("agent", answer_id, answer[:6]),
                chunk("agent", answer_id, answer[6:]),
                update(
                    "usage_update", used=999999, cost={"amount": 900, "currency": "USD"}
                ),
            )
            if mode == "disconnect":
                self.enqueue(None)
            elif mode == "wrong_reply":
                self.enqueue(
                    {
                        "jsonrpc": "2.0",
                        "id": frame["id"] + 1,
                        "result": {"stopReason": "end_turn"},
                    }
                )
            else:
                reply(
                    stopReason="end_turn",
                    usage={"inputTokens": 99999},
                    _meta={},
                    **(
                        {} if mode.startswith("native_") else {"userMessageId": user_id}
                    ),
                )
        if method == "session/cancel":
            assert frame == {
                "jsonrpc": "2.0",
                "method": "session/cancel",
                "params": {"sessionId": SESSION},
            }
            if mode == "cancel":
                self.enqueue(
                    {
                        "jsonrpc": "2.0",
                        "id": self.prompt_id,
                        "result": {"stopReason": "cancelled"},
                    }
                )
            if mode == "cancel_rpc":
                self.enqueue(
                    {
                        "jsonrpc": "2.0",
                        "id": self.prompt_id,
                        "error": {
                            "code": -32800,
                            "message": "Sensitive remote message",
                        },
                    }
                )
            if mode == "cancel_disconnect":
                self.enqueue(None)

    async def receive(self):
        if self.source.pace:
            await asyncio.sleep(self.source.pace)
        response = await self.frames.get()
        if (
            response
            and response.get("params", {})
            .get("update", {})
            .get("content", {})
            .get("text")
            == "Partial"
        ):
            self.source.partial.set()
        return response

    async def aclose(self):
        self.closed = True


def adapter(transport, idle=1):
    return OpenCodeAdapter(
        transport, isolation_id=uuid4(), model=MODEL, read_idle_seconds=idle
    )


def methods(connection):
    return [call["method"] for call in connection.calls if "method" in call]


@pytest.mark.asyncio
async def test_pinned_abi_read_only_identity_contract_and_validated_reconnect():
    fixture = FixtureTransport()
    session = adapter(fixture)
    seen = []
    first = await session.run("first", on_text=seen.append)
    second = await session.run("second", resume=True, on_text=seen.append)
    third = await session.run("third", resume=True)
    assert first.session_id == second.session_id == third.session_id == SESSION
    assert first.stop_reason == second.stop_reason == third.stop_reason == "end_turn"
    assert first.text == "Reply to first 世界" and second.text == "Reply to second 世界"
    assert "".join(seen) == first.text + second.text
    assert len(set(fixture.opens)) == 1
    launch = fixture.opens[0]
    assert launch.version == "1.19.6"
    assert launch.argv == (
        "acp",
        "--cwd",
        "/workspace",
        "--hostname",
        "127.0.0.1",
        "--port",
        "0",
        "--no-mdns",
    )
    env = launch.trusted_environment()
    assert json.loads(env["OPENCODE_PERMISSION"]) == {"*": "deny"}
    assert env["OPENCODE_DISABLE_PROJECT_CONFIG"] == "1"
    cfg = json.loads(env["OPENCODE_CONFIG_CONTENT"])
    assert cfg["plugin"] == [] and cfg["mcp"] == {} and cfg["share"] == "disabled"
    assert cfg["agent"]["sakura-text"]["permission"] == {"*": "deny"}
    assert methods(fixture.connections[0]) == [
        "initialize",
        "session/new",
        "session/prompt",
    ]
    assert methods(fixture.connections[1]) == [
        "initialize",
        "session/load",
        "session/prompt",
    ]
    assert methods(fixture.connections[2]) == [
        "initialize",
        "session/load",
        "session/prompt",
    ]
    assert all(connection.closed for connection in fixture.connections)


@pytest.mark.asyncio
async def test_native_completion_loads_the_missing_user_id_without_a_second_prompt():
    transport = FixtureTransport()
    transport.mode = "native_completion"
    session = adapter(transport)

    first = await session.run("first")
    assert first.text == "Reply to first 世界"
    assert methods(transport.connections[0]) == [
        "initialize",
        "session/new",
        "session/prompt",
        "session/load",
    ]
    second = await session.run("second", resume=True)
    assert (
        second.session_id == first.session_id and second.text == "Reply to second 世界"
    )
    assert methods(transport.connections[1]).count("session/prompt") == 1
    assert all(connection.closed for connection in transport.connections)


@pytest.mark.asyncio
async def test_native_completion_cannot_checkpoint_different_stored_text():
    transport = FixtureTransport()
    transport.mode = "native_replay_changed"
    session = adapter(transport)
    with pytest.raises(OpenCodeError, match="opencode_history_mismatch"):
        await session.run("preserve exact text")
    with pytest.raises(OpenCodeError, match="opencode_no_verified_checkpoint"):
        await session.run("do not replay", resume=True)
    assert len(transport.connections) == 1
    assert methods(transport.connections[0]).count("session/prompt") == 1
    assert transport.connections[0].closed


@pytest.mark.asyncio
async def test_native_completion_without_load_still_returns_the_observed_answer():
    transport = FixtureTransport()
    transport.mode = "native_no_load"
    session = adapter(transport)
    result = await session.run("answer once")
    assert result.text == "Reply to answer once 世界"
    assert "session/load" not in methods(transport.connections[0])
    with pytest.raises(OpenCodeError, match="opencode_no_verified_checkpoint"):
        await session.run("do not replay", resume=True)


def test_managed_launch_only_accepts_the_host_bound_loopback_model():
    relay = OpenCodeProviderRelay(43823, 8192, 1024)
    env = OpenCodeLaunch(uuid4(), OPENCODE_RELAY_MODEL, relay).trusted_environment()
    config = json.loads(env["OPENCODE_CONFIG_CONTENT"])
    assert config["model"] == config["small_model"] == OPENCODE_RELAY_MODEL
    assert config["enabled_providers"] == ["sakura"]
    assert config["agent"]["title"] == config["agent"]["summary"] == {"disable": True}
    assert config["provider"]["sakura"]["options"] == {
        "apiKey": "sakura-loopback",
        "baseURL": "http://127.0.0.1:43823/v1",
        "timeout": False,
        "headerTimeout": False,
        "chunkTimeout": False,
    }
    assert config["provider"]["sakura"]["models"]["selected"]["tool_call"] is False
    with pytest.raises(OpenCodeError, match="opencode_model_mismatch"):
        OpenCodeLaunch(uuid4(), MODEL, relay).trusted_environment()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "error"),
    [
        ("no_load", "load_unavailable"),
        ("replay_empty", "history_mismatch"),
        ("replay_changed", "history_mismatch"),
        ("replay_id_changed", "history_mismatch"),
        ("replay_wrong_session", "session_mismatch"),
        ("mode_changed", "config_mismatch"),
    ],
)
async def test_reconnect_refuses_unverified_history_and_does_not_send_prompt(
    mode, error
):
    fixture = FixtureTransport()
    session = adapter(fixture)
    await session.run("first")
    fixture.mode = mode
    with pytest.raises(OpenCodeError, match=f"^opencode_{error}$"):
        await session.run("must not submit", resume=True)
    assert "session/prompt" not in methods(fixture.connections[-1])
    assert fixture.connections[-1].closed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "error"),
    [
        ("different_version", "version_mismatch"),
        ("different_protocol", "version_mismatch"),
        ("different_owner", "scope_mismatch"),
        ("foreign_update", "session_mismatch"),
        ("early_wrong_session", "session_mismatch"),
        ("model_changed", "config_mismatch"),
        ("unknown_tool", "unexpected_capability"),
        ("config_update", "unexpected_capability"),
        ("unknown_command", "unexpected_capability"),
        ("child", "unexpected_capability"),
        ("resource", "unexpected_capability"),
        ("permission", "unexpected_capability"),
        ("multiple_assistants", "unexpected_message"),
        ("filesystem", "unexpected_capability"),
        ("wrong_reply", "response_mismatch"),
    ],
)
async def test_rejects_wrong_identity_unknown_tools_and_permission_requests(
    mode, error
):
    fixture = FixtureTransport()
    fixture.mode = mode
    with pytest.raises(OpenCodeError, match=f"^opencode_{error}$"):
        await adapter(fixture).run("plain prompt")
    wire = fixture.connections[0]
    assert wire.closed
    if mode == "different_owner":
        assert not wire.calls
    if mode == "permission":
        assert wire.calls[-2] == {
            "jsonrpc": "2.0",
            "id": "peer-control",
            "result": {"outcome": {"outcome": "cancelled"}},
        }
        assert methods(wire)[-1] == "session/cancel"
    if mode == "filesystem":
        assert wire.calls[-2]["error"]["code"] == -32601
        assert "path" not in repr(wire.calls[-2])


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["cancel", "cancel_rpc", "cancel_disconnect"])
async def test_cancel_uses_known_scope_and_requires_correlated_terminal_response(mode):
    fixture = FixtureTransport()
    fixture.mode = mode
    session = adapter(fixture)
    stop = asyncio.Event()
    task = asyncio.create_task(session.run("cancel this", cancel_event=stop))
    await fixture.partial.wait()
    stop.set()
    if mode == "cancel_disconnect":
        with pytest.raises(OpenCodeError, match="^opencode_outcome_unknown$"):
            await task
    else:
        assert (await task).stop_reason == "cancelled"
    wire = fixture.connections[0]
    assert methods(wire).count("session/cancel") == 1 and wire.closed
    with pytest.raises(OpenCodeError, match="^opencode_no_verified_checkpoint$"):
        await session.run("must not replay", resume=True)
    assert len(fixture.connections) == 1


@pytest.mark.asyncio
async def test_cancel_before_session_and_direct_task_cancel_release_the_scope():
    fixture = FixtureTransport()
    fixture.mode = "stall_init"
    stop = asyncio.Event()
    task = asyncio.create_task(
        adapter(fixture).run("cancel at setup", cancel_event=stop)
    )
    await fixture.partial.wait()
    stop.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert (
        methods(fixture.connections[0]) == ["initialize"]
        and fixture.connections[0].closed
    )

    fixture.mode = "stall_prompt"
    fixture.partial.clear()
    task = asyncio.create_task(adapter(fixture).run("cancel directly"))
    await fixture.partial.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert (
        methods(fixture.connections[-1])[-1] == "session/cancel"
        and fixture.connections[-1].closed
    )


@pytest.mark.asyncio
async def test_disconnected_active_prompt_is_never_replayed_after_an_older_checkpoint():
    fixture = FixtureTransport()
    session = adapter(fixture)
    await session.run("first")
    fixture.mode = "disconnect"
    with pytest.raises(OpenCodeError, match="^opencode_outcome_unknown$"):
        await session.run("ambiguous", resume=True)
    assert fixture.history[-2][2] == "ambiguous"
    with pytest.raises(OpenCodeError, match="^opencode_no_verified_checkpoint$"):
        await session.run("ambiguous", resume=True)
    assert (
        sum(
            methods(connection).count("session/prompt")
            for connection in fixture.connections
        )
        == 2
    )


@pytest.mark.asyncio
async def test_owned_adapter_does_not_admit_a_second_overlapping_turn():
    fixture = FixtureTransport()
    fixture.mode = "stall_prompt"
    session = adapter(fixture)
    task = asyncio.create_task(session.run("first"))
    await fixture.partial.wait()
    with pytest.raises(OpenCodeError, match="^opencode_turn_active$"):
        await session.run("overlap")
    assert len(fixture.connections) == 1
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert fixture.connections[0].closed


@pytest.mark.asyncio
async def test_only_stream_inactivity_limits_an_active_turn():
    fixture = FixtureTransport(pace=0.028)
    start = asyncio.get_running_loop().time()
    assert (await adapter(fixture, idle=0.16).run("paced")).stop_reason == "end_turn"
    assert asyncio.get_running_loop().time() - start > 0.16

    fixture = FixtureTransport()
    fixture.mode = "stall_prompt"
    with pytest.raises(OpenCodeError, match="^opencode_outcome_unknown$"):
        await adapter(fixture, idle=0.02).run("paused")
    assert fixture.connections[0].closed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "prompt", ["/compact", " \t/compact", "\ufeff/review", "\ud800", " ", "\ufeff "]
)
async def test_unsuitable_prompts_never_open_transport(prompt):
    fixture = FixtureTransport()
    with pytest.raises(OpenCodeError, match="opencode_invalid_(prompt|text)"):
        await adapter(fixture).run(prompt)
    assert not fixture.opens
