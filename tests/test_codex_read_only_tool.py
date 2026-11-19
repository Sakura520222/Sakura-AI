"""Exercise the pinned native tool protocol through the adapter transport."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from backend.services.codex_app_server import (
    CodexAppServerSession,
    CodexProtocolError,
    CodexReadOnlyCall,
    CodexReadOnlyTool,
)
from tests.test_codex_app_server import (
    FixtureTransport,
    complete,
    open_session,
    protected_thread,
    turn_event,
)

_TOOL = "fixture_lookup"
_DESCRIPTION = "Read one symbol from a fixed fixture table"
_ARGUMENTS = {"symbol": "fixture_sum"}


def tool_schema():
    return {
        "type": "object",
        "properties": {"symbol": {"type": "string"}},
        "required": ["symbol"],
        "additionalProperties": False,
    }


async def opened_tool_thread():
    transport = FixtureTransport()
    session = CodexAppServerSession(transport)
    schema = tool_schema()
    opening = asyncio.create_task(
        session.open_tool_thread(
            model="fixture-model",
            tool=CodexReadOnlyTool(_TOOL, _DESCRIPTION, schema),
        )
    )
    assert await transport.next_sent() == {
        "id": 1,
        "method": "initialize",
        "params": {
            "clientInfo": {"name": "sakura_ai", "title": "Sakura AI", "version": "0.1"},
            "capabilities": {"experimentalApi": True},
        },
    }
    transport.deliver({"id": 1, "result": {"userAgent": "codex/0.170.0 fixture"}})
    assert await transport.next_sent() == {"method": "initialized", "params": {}}
    assert await transport.next_sent() == {
        "id": 2,
        "method": "thread/start",
        "params": {
            "cwd": "/workspace",
            "sandbox": "read-only",
            "approvalPolicy": "never",
            "approvalsReviewer": "user",
            "model": "fixture-model",
            "ephemeral": True,
            "dynamicTools": [
                {
                    "type": "function",
                    "name": _TOOL,
                    "description": _DESCRIPTION,
                    "inputSchema": schema,
                }
            ],
        },
    }
    # The trusted definition was snapshotted before the first RPC.
    schema["properties"]["symbol"]["type"] = "integer"
    transport.deliver(
        {
            "id": 2,
            "result": protected_thread({"id": "thread_fixture", "ephemeral": True}),
        }
    )
    assert await opening == "thread_fixture"
    return session, transport


async def tool_turn(session, transport, execute, *, early=(), on_delta=None):
    task = asyncio.create_task(
        session.run_tool_turn("Find the symbol", execute=execute, on_delta=on_delta)
    )
    assert await transport.next_sent() == {
        "id": 3,
        "method": "turn/start",
        "params": {
            "threadId": "thread_fixture",
            "input": [{"type": "text", "text": "Find the symbol"}],
            "approvalPolicy": "never",
            "approvalsReviewer": "user",
            "sandboxPolicy": {"type": "readOnly", "networkAccess": False},
        },
    }
    for frame in early:
        transport.deliver(frame)
    transport.deliver({"id": 3, "result": {"turn": {"id": "turn_fixture"}}})
    return task


def tool_request(**overrides):
    return {
        "id": "rpc_fixture",
        "method": "item/tool/call",
        "params": {
            "threadId": "thread_fixture",
            "turnId": "turn_fixture",
            "callId": "call_fixture",
            "tool": _TOOL,
            "namespace": None,
            "arguments": dict(_ARGUMENTS),
            **overrides,
        },
    }


def tool_item(method="item/started", **overrides):
    return turn_event(
        method,
        item={
            "type": "dynamicToolCall",
            "id": "call_fixture",
            "tool": _TOOL,
            "arguments": dict(_ARGUMENTS),
            "namespace": None,
            "status": "inProgress" if method == "item/started" else "completed",
            **overrides,
        },
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("early_request", [False, True])
async def test_tool_requires_a_matching_native_item_and_completes_one_read(
    early_request,
):
    session, transport = await opened_tool_thread()
    execute = AsyncMock(return_value="Fixture symbol found")
    text = AsyncMock()
    early = [tool_request()] if early_request else []
    task = await tool_turn(session, transport, execute, early=early, on_delta=text)
    transport.deliver(tool_item())
    if not early_request:
        transport.deliver(tool_request())
    assert await transport.next_sent() == {
        "id": "rpc_fixture",
        "result": {
            "success": True,
            "contentItems": [{"type": "inputText", "text": "Fixture symbol found"}],
        },
    }
    execute.assert_awaited_once_with(
        CodexReadOnlyCall(
            "thread_fixture",
            "turn_fixture",
            "call_fixture",
            _TOOL,
            _ARGUMENTS,
        )
    )
    transport.deliver(tool_item("item/completed", success=True))
    transport.deliver(turn_event("item/agentMessage/delta", delta="Found it"))
    transport.deliver(complete())
    assert (await task).status == "completed"
    text.assert_awaited_once_with("Found it")
    with pytest.raises(CodexProtocolError, match="required state"):
        await session.run_tool_turn("Do not reuse", execute=execute)
    await session.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "frame",
    [
        tool_request(threadId="other-thread"),
        tool_request(turnId="other-turn"),
        tool_request(callId="other-call"),
        tool_request(tool="unapproved_tool"),
        tool_request(namespace="other"),
        tool_request(arguments={"symbol": "different"}),
        tool_request(arguments={"symbol": "fixture_sum", "extra": True}),
        {**tool_request(), "id": True},
        {key: value for key, value in tool_request().items() if key != "id"},
    ],
)
async def test_malformed_or_foreign_tool_request_never_invokes_host(frame):
    session, transport = await opened_tool_thread()
    execute = AsyncMock()
    task = await tool_turn(session, transport, execute)
    transport.deliver(tool_item())
    transport.deliver(frame)
    with pytest.raises(CodexProtocolError):
        await task
    execute.assert_not_called()
    assert transport.sent.empty()
    await session.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    [
        "missing_start",
        "missing_completion",
        "duplicate_request",
        "wrong_completion",
        "failed_completion",
    ],
)
async def test_missing_or_replayed_lifecycle_is_not_completed(fault):
    session, transport = await opened_tool_thread()
    execute = AsyncMock(return_value="read evidence")
    task = await tool_turn(session, transport, execute)
    if fault != "missing_start":
        transport.deliver(tool_item())
    transport.deliver(tool_request())
    if fault != "missing_start":
        assert (await transport.next_sent())["id"] == "rpc_fixture"
    if fault == "duplicate_request":
        transport.deliver(tool_request())
    if fault == "wrong_completion":
        transport.deliver(tool_item("item/completed", id="other-call"))
    if fault == "failed_completion":
        transport.deliver(tool_item("item/completed", success=False))
    transport.deliver(complete())
    with pytest.raises(CodexProtocolError):
        await task
    assert execute.await_count == (0 if fault == "missing_start" else 1)
    assert transport.sent.empty()
    await session.aclose()


@pytest.mark.asyncio
async def test_tool_mode_cannot_approve_native_side_effects():
    session, transport = await opened_tool_thread()
    execute = AsyncMock()
    task = await tool_turn(session, transport, execute)
    for method in (
        "item/commandExecution/requestApproval",
        "item/fileChange/requestApproval",
    ):
        transport.deliver({"id": "approval", "method": method, "params": {}})
        assert await transport.next_sent() == {
            "id": "approval",
            "result": {"decision": "decline"},
        }
    transport.deliver(turn_event("item/started", item={"type": "commandExecution"}))
    with pytest.raises(CodexProtocolError, match="Unverified native Codex tool event"):
        await task
    execute.assert_not_called()
    await session.aclose()


@pytest.mark.asyncio
async def test_interrupt_prevents_a_late_read_reply():
    session, transport = await opened_tool_thread()
    entered, release = asyncio.Event(), asyncio.Event()

    async def execute(_call):
        entered.set()
        await release.wait()
        return "Late result"

    task = await tool_turn(session, transport, execute)
    transport.deliver(tool_item())
    transport.deliver(tool_request())
    await asyncio.wait_for(entered.wait(), 2)
    assert await session.interrupt()
    assert (await transport.next_sent())["method"] == "turn/interrupt"
    release.set()
    with pytest.raises(CodexProtocolError, match="no longer owns its reply"):
        await task
    assert transport.sent.empty()
    await session.aclose()


@pytest.mark.asyncio
async def test_text_session_can_never_enter_the_tool_lane():
    session, transport = await open_session()
    execute = AsyncMock()
    with pytest.raises(CodexProtocolError, match="tool lane is unavailable"):
        await session.run_tool_turn("No opt-in", execute=execute)
    assert transport.sent.empty()
    await session.aclose()


@pytest.mark.asyncio
async def test_unpinned_tool_handshake_does_not_open_thread():
    transport = FixtureTransport()
    session = CodexAppServerSession(transport)
    opening = asyncio.create_task(
        session.open_tool_thread(
            model="fixture-model",
            tool=CodexReadOnlyTool(_TOOL, _DESCRIPTION, tool_schema()),
        )
    )
    assert (await transport.next_sent())["method"] == "initialize"
    transport.deliver({"id": 1, "result": {"userAgent": "codex/0.171.0 fixture"}})
    with pytest.raises(CodexProtocolError, match="pinned version"):
        await opening
    assert transport.sent.empty()
    await session.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("result", ["", "x" * (1024 * 1024)], ids=["empty", "large"])
async def test_invalid_read_result_is_not_sent(result):
    session, transport = await opened_tool_thread()
    execute = AsyncMock(return_value=result)
    task = await tool_turn(session, transport, execute)
    transport.deliver(tool_item())
    transport.deliver(tool_request())
    with pytest.raises(CodexProtocolError):
        await task
    assert execute.await_count == 1
    assert transport.sent.empty()
    await session.aclose()
