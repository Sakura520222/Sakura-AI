"""Exercise the documented JSONL contract without launching Codex."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import Request

from backend.api.v1 import agent_management
from backend.services.codex_app_server import (
    NATIVE_APPROVAL_PARAMETERS,
    CodexApprovalMode,
    CodexAppServerSession,
    CodexProtocolError,
    CodexTurnResult,
)
from backend.services.codex_workspace_approval import (
    COMMAND_APPROVAL,
    FILE_APPROVAL,
    CodexApprovalDecision,
    CodexWorkspaceApprovals,
    InvalidWorkspaceApproval,
)


class FixtureTransport:
    def __init__(self):
        self.sent = asyncio.Queue()
        self.incoming = asyncio.Queue()
        self.closed = 0

    async def send_line(self, line):
        assert line.endswith(b"\n")
        await self.sent.put(json.loads(line))

    async def receive_line(self, maximum_bytes):
        assert maximum_bytes == 1024 * 1024
        return await self.incoming.get()

    async def aclose(self):
        self.closed += 1
        self.incoming.put_nowait(b"")

    def deliver(self, frame):
        self.incoming.put_nowait(json.dumps(frame).encode() + b"\n")

    async def next_sent(self):
        return await asyncio.wait_for(self.sent.get(), timeout=2)


async def initialize():
    transport = FixtureTransport()
    session = CodexAppServerSession(transport)
    handshake = asyncio.create_task(session.initialize())
    assert await transport.next_sent() == {
        "id": 1,
        "method": "initialize",
        "params": {
            "clientInfo": {"name": "sakura_ai", "title": "Sakura AI", "version": "0.1"}
        },
    }
    transport.deliver({"id": 1, "result": {}})
    await handshake
    assert await transport.next_sent() == {"method": "initialized", "params": {}}
    return session, transport


async def open_session():
    session, transport = await initialize()
    opening = asyncio.create_task(session.open_thread(model="fixture-model"))
    outgoing = await transport.next_sent()
    assert outgoing == {
        "id": 2,
        "method": "thread/start",
        "params": {
            "cwd": "/workspace",
            "approvalPolicy": "never",
            "approvalsReviewer": "user",
            "sandbox": "read-only",
            "model": "fixture-model",
        },
    }
    transport.deliver({"id": 2, "result": protected_thread({"id": "thread_fixture"})})
    assert await opening == "thread_fixture"
    return session, transport


async def open_workspace_session(mode, *, isolated_executor=False):
    wire = FixtureTransport()
    session = CodexAppServerSession(wire)
    opening = asyncio.create_task(
        session.open_workspace_thread(
            model="fixture-model",
            approval_mode=mode,
            isolated_executor=isolated_executor,
        )
    )
    hello = await wire.next_sent()
    assert hello["params"]["capabilities"] == {"experimentalApi": True}
    wire.deliver({"id": hello["id"], "result": {"userAgent": "sakura_ai/0.170.0"}})
    assert (await wire.next_sent())["method"] == "initialized"
    if isolated_executor:
        registration = await wire.next_sent()
        assert registration["method"] == "environment/add"
        assert registration["params"] == {
            "environmentId": "sakura-workspace",
            "execServerUrl": "ws://127.0.0.1:7446",
        }
        wire.deliver({"id": registration["id"], "result": {}})
    thread = await wire.next_sent()
    assert thread["method"] == "thread/start"
    assert thread["params"] == {
        "cwd": "/workspace",
        "sandbox": "read-only" if mode == CodexApprovalMode.ASK else "workspace-write",
        "ephemeral": True,
        "model": "fixture-model",
        **NATIVE_APPROVAL_PARAMETERS[mode].rpc_fields(),
        **(
            {
                "environments": [
                    {"environmentId": "sakura-workspace", "cwd": "/workspace"}
                ]
            }
            if isolated_executor
            else {}
        ),
    }
    wire.deliver(
        {
            "id": thread["id"],
            "result": {
                "thread": {"id": "thread_fixture", "ephemeral": True},
                "cwd": "/workspace",
                "model": "fixture-model",
                "sandbox": {
                    "type": "readOnly"
                    if mode == CodexApprovalMode.ASK
                    else "workspaceWrite",
                    "networkAccess": False,
                },
                **NATIVE_APPROVAL_PARAMETERS[mode].rpc_fields(),
            },
        }
    )
    assert await opening == "thread_fixture"
    return session, wire


_WORKSPACE_TURN = {"threadId": "thread_fixture", "turnId": "turn_fixture"}


@pytest.mark.asyncio
async def test_native_turn_selects_the_admitted_execution_environment():
    session, wire = await open_workspace_session(
        CodexApprovalMode.ASK, isolated_executor=True
    )
    decide = AsyncMock(side_effect=AssertionError("No approval should be requested"))
    turn = asyncio.create_task(
        session.run_workspace_turn("Read the workspace path", on_approval=decide)
    )
    request = await wire.next_sent()
    assert request["params"]["environments"] == [
        {"environmentId": "sakura-workspace", "cwd": "/workspace"},
    ]
    wire.deliver({"id": request["id"], "result": {"turn": {"id": "turn_fixture"}}})
    wire.deliver(
        {
            "method": "turn/completed",
            "params": {
                "threadId": "thread_fixture",
                "turn": {"id": "turn_fixture", "status": "completed"},
            },
        }
    )
    assert (await turn).status == "completed"
    decide.assert_not_awaited()
    await session.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("reply_turn", ["turn_fixture", "other_turn", None])
async def test_native_guidance_requires_acknowledgement_from_the_current_turn(
    reply_turn,
):
    session, wire = await open_workspace_session(CodexApprovalMode.BYPASS)
    started = asyncio.Event()

    async def observe_start(_thread_id, _turn_id):
        started.set()

    turn = asyncio.create_task(
        session.run_workspace_turn("Test", on_started=observe_start)
    )
    start = await wire.next_sent()
    wire.deliver({"id": start["id"], "result": {"turn": {"id": "turn_fixture"}}})
    await started.wait()
    steering = asyncio.create_task(
        session.steer_workspace_turn("Keep the existing title.", "prompt_fixture")
    )
    request = await wire.next_sent()
    assert request["method"] == "turn/steer"
    assert request["params"] == {
        "threadId": "thread_fixture",
        "expectedTurnId": "turn_fixture",
        "clientUserMessageId": "prompt_fixture",
        "input": [{"type": "text", "text": "Keep the existing title."}],
    }
    if reply_turn is not None:
        wire.deliver({"id": request["id"], "result": {"turnId": reply_turn}})
    if reply_turn == "other_turn":
        with pytest.raises(CodexProtocolError, match="another turn"):
            await turn
    else:
        wire.deliver(
            {
                "method": "turn/completed",
                "params": {
                    "threadId": "thread_fixture",
                    "turn": {"id": "turn_fixture", "status": "completed"},
                },
            }
        )
        assert (await turn).status == "completed"
    assert await steering is (reply_turn == "turn_fixture")
    assert await session.steer_workspace_turn("Late instruction.", "later") is None


def command_approval_frames(wire, *, request_turn="turn_fixture"):
    item = {
        "id": "command_fixture",
        "type": "commandExecution",
        "status": "inProgress",
        "cwd": "/workspace",
        "command": "printf harmless",
    }
    wire.deliver(
        {"method": "item/started", "params": {**_WORKSPACE_TURN, "item": item}}
    )
    wire.deliver(
        {
            "id": 0,
            "method": COMMAND_APPROVAL,
            "params": {
                **_WORKSPACE_TURN,
                "turnId": request_turn,
                "itemId": item["id"],
                "kind": "command",
                "startedAtMs": 1,
                "cwd": item["cwd"],
                "command": item["command"],
                "availableDecisions": ["accept", "cancel", "acceptForSession"],
            },
        }
    )


@pytest.mark.asyncio
async def test_native_workspace_approval_cannot_cross_turns():
    session, wire = await open_workspace_session(CodexApprovalMode.ASK)
    decide = AsyncMock(return_value=CodexApprovalDecision.ACCEPT)
    turn = asyncio.create_task(session.run_workspace_turn("Test", on_approval=decide))
    start = await wire.next_sent()
    assert start["params"]["sandboxPolicy"] == {
        "type": "readOnly",
        "networkAccess": False,
    }
    wire.deliver({"id": start["id"], "result": {"turn": {"id": "turn_fixture"}}})
    command_approval_frames(wire, request_turn="other_turn")
    with pytest.raises(CodexProtocolError, match="outside its active item"):
        await turn
    decide.assert_not_awaited()
    assert wire.sent.empty()
    await session.aclose()


@pytest.mark.asyncio
async def test_interrupt_cancels_a_waiting_workspace_approval():
    session, wire = await open_workspace_session(CodexApprovalMode.ASK)
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def decide(request):
        assert request.decisions == (
            CodexApprovalDecision.ACCEPT,
            CodexApprovalDecision.CANCEL,
        )
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    turn = asyncio.create_task(session.run_workspace_turn("Test", on_approval=decide))
    start = await wire.next_sent()
    wire.deliver({"id": start["id"], "result": {"turn": {"id": "turn_fixture"}}})
    command_approval_frames(wire)
    await asyncio.wait_for(started.wait(), 2)
    assert await session.steer_workspace_turn("Wait for the decision", "guide") is None
    assert await session.interrupt()
    interrupt = await wire.next_sent()
    assert interrupt["method"] == "turn/interrupt"
    wire.deliver({"id": interrupt["id"], "result": {}})
    wire.deliver(
        {
            "method": "turn/completed",
            "params": {
                "threadId": "thread_fixture",
                "turn": {"id": "turn_fixture", "status": "interrupted"},
            },
        }
    )
    assert (await turn).status == "interrupted"
    assert cancelled.is_set() and wire.sent.empty()
    await session.aclose()


def test_native_command_tool_completion_matches_the_approved_effect_once():
    effects = CodexWorkspaceApprovals("thread_fixture", "turn_fixture")
    item = {
        "id": "command_fixture",
        "type": "commandExecution",
        "status": "inProgress",
        "cwd": "/workspace/docs",
        "command": "pwd",
    }
    effects.observe("item/started", _WORKSPACE_TURN, item)
    request = effects.request(
        COMMAND_APPROVAL,
        1,
        {
            **_WORKSPACE_TURN,
            "itemId": item["id"],
            "startedAtMs": 1,
            "command": item["command"],
            "cwd": item["cwd"],
        },
    )
    completed = {**item, "status": "completed", "exitCode": 0}
    with pytest.raises(InvalidWorkspaceApproval, match="does not match"):
        effects.observe(
            "item/completed", _WORKSPACE_TURN, {**completed, "cwd": "/workspace"}
        )
    receipt = effects.observe("item/completed", _WORKSPACE_TURN, completed)
    assert receipt.effect == request.effect and receipt.exit_code == 0
    with pytest.raises(InvalidWorkspaceApproval, match="already observed"):
        effects.observe("item/started", _WORKSPACE_TURN, item)


def test_native_file_approval_retains_exact_diff_and_rejects_an_external_move():
    effects = CodexWorkspaceApprovals("thread_fixture", "turn_fixture")
    preview = {
        "path": "/workspace/docs/a.md",
        "kind": {"type": "update", "move_path": "docs/b.md"},
        "diff": "@@\n-Hi\n+Hello\n",
    }
    item = {
        "id": "patch_1",
        "type": "fileChange",
        "status": "inProgress",
        "changes": [preview],
    }
    effects.observe("item/started", _WORKSPACE_TURN, item)
    req = {**_WORKSPACE_TURN, "itemId": "patch_1", "startedAtMs": 1}
    with pytest.raises(InvalidWorkspaceApproval, match="does not match"):
        effects.request(FILE_APPROVAL, 8, {**req, "grantRoot": "/etc"})
    native = effects.request(FILE_APPROVAL, 8, req)
    (change,) = native.effect.changes
    assert (change.path, change.move_path, change.diff) == (
        preview["path"],
        preview["kind"]["move_path"],
        preview["diff"],
    )
    with pytest.raises(InvalidWorkspaceApproval, match="outside its active item"):
        effects.request(FILE_APPROVAL, 8, req)
    with pytest.raises(InvalidWorkspaceApproval, match="move is invalid"):
        effects.observe(
            "item/started",
            _WORKSPACE_TURN,
            {
                **item,
                "id": "patch_2",
                "changes": [
                    {**preview, "kind": {"type": "update", "move_path": "../b.md"}}
                ],
            },
        )


def protected_thread(thread):
    return {
        "thread": thread,
        "approvalPolicy": "never",
        "approvalsReviewer": "user",
        "sandbox": {"type": "readOnly", "networkAccess": False},
    }


def turn_event(method, *, thread="thread_fixture", turn="turn_fixture", **params):
    return {"method": method, "params": {"threadId": thread, "turnId": turn, **params}}


def complete(status="completed"):
    return {
        "method": "turn/completed",
        "params": {
            "threadId": "thread_fixture",
            "turn": {"id": "turn_fixture", "status": status},
        },
    }


async def start_turn(session, transport, on_delta=None):
    running = asyncio.create_task(
        session.run_turn("Read the fixture", on_delta=on_delta)
    )
    request = await transport.next_sent()
    assert request["id"] == 3 and request["method"] == "turn/start"
    assert request["params"]["threadId"] == "thread_fixture"
    assert request["params"]["approvalPolicy"] == "never"
    assert request["params"]["approvalsReviewer"] == "user"
    assert request["params"]["sandboxPolicy"] == {
        "type": "readOnly",
        "networkAccess": False,
    }
    return running


@pytest.mark.asyncio
async def test_scoped_deltas_and_usage_evidence_survive_early_notifications():
    session, transport = await open_session()
    received = AsyncMock()
    running = await start_turn(session, transport, received)
    transport.deliver(turn_event("item/agentMessage/delta", delta="first"))
    transport.deliver(
        {"id": 3, "result": {"turn": {"id": "turn_fixture", "status": "inProgress"}}}
    )
    transport.deliver(
        turn_event("item/agentMessage/delta", thread="other_session", delta="foreign")
    )
    transport.deliver(
        turn_event(
            "thread/tokenUsage/updated", tokenUsage={"total": {"inputTokens": 11}}
        )
    )
    transport.deliver(
        turn_event(
            "thread/tokenUsage/updated", tokenUsage={"total": {"inputTokens": 11}}
        )
    )
    transport.deliver(turn_event("item/agentMessage/delta", delta="second"))
    transport.deliver(complete())

    assert await running == CodexTurnResult(
        "thread_fixture", "turn_fixture", "completed", True
    )
    assert [item.args[0] for item in received.await_args_list] == ["first", "second"]
    await session.aclose()


@pytest.mark.asyncio
async def test_foreign_or_empty_usage_does_not_create_accounting_evidence():
    session, transport = await open_session()
    running = await start_turn(session, transport)
    transport.deliver({"id": 3, "result": {"turn": {"id": "turn_fixture"}}})
    transport.deliver(
        turn_event(
            "thread/tokenUsage/updated",
            turn="foreign_turn",
            tokenUsage={"total": {"inputTokens": 50}},
        )
    )
    transport.deliver(turn_event("thread/tokenUsage/updated", tokenUsage={}))
    transport.deliver(complete())
    assert not (await running).usage_event_observed
    await session.aclose()


@pytest.mark.asyncio
async def test_approval_permissions_and_credentials_cannot_be_granted():
    session, transport = await open_session()
    running = await start_turn(session, transport)
    transport.deliver({"id": 3, "result": {"turn": {"id": "turn_fixture"}}})
    transport.deliver(
        {
            "method": "item/commandExecution/requestApproval",
            "id": "shell",
            "params": {"threadId": "thread_fixture", "turnId": "turn_fixture"},
        }
    )
    assert await transport.next_sent() == {
        "id": "shell",
        "result": {"decision": "decline"},
    }
    transport.deliver(
        {
            "method": "item/fileChange/requestApproval",
            "id": "file-change",
            "params": {"threadId": "thread_fixture", "turnId": "turn_fixture"},
        }
    )
    assert await transport.next_sent() == {
        "id": "file-change",
        "result": {"decision": "decline"},
    }
    transport.deliver(
        {
            "method": "item/permissions/requestApproval",
            "id": "permissions",
            "params": {
                "threadId": "thread_fixture",
                "turnId": "turn_fixture",
                "permissions": {"network": {"enabled": True}},
            },
        }
    )
    assert await transport.next_sent() == {
        "id": "permissions",
        "result": {"permissions": {}, "scope": "turn"},
    }
    transport.deliver(
        {
            "method": "account/chatgptAuthTokens/refresh",
            "id": "credentials",
            "params": {},
        }
    )
    assert await transport.next_sent() == {
        "id": "credentials",
        "error": {"code": -32601, "message": "Server request declined"},
    }
    transport.deliver(complete())
    assert (await running).status == "completed"
    await session.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("conflicting", [False, True])
async def test_interrupt_sends_only_once_and_reconciles_ack_and_terminal_event(
    conflicting,
):
    session, transport = await open_session()
    saw_delta = asyncio.Event()

    async def see_delta(_):
        saw_delta.set()

    running = await start_turn(session, transport, see_delta)
    transport.deliver({"id": 3, "result": {"turn": {"id": "turn_fixture"}}})
    transport.deliver(turn_event("item/agentMessage/delta", delta="working"))
    await asyncio.wait_for(saw_delta.wait(), timeout=2)
    assert await session.interrupt()
    assert await session.interrupt()
    assert await transport.next_sent() == {
        "id": 4,
        "method": "turn/interrupt",
        "params": {"threadId": "thread_fixture", "turnId": "turn_fixture"},
    }
    assert transport.sent.empty()
    transport.deliver(complete("interrupted"))
    await asyncio.sleep(0)
    assert not running.done()
    if conflicting:
        transport.deliver(complete())
        with pytest.raises(CodexProtocolError, match="conflicting terminal statuses"):
            await running
    else:
        transport.deliver({"id": 4, "result": {}})
        assert (await running).status == "interrupted"
    await session.aclose()


@pytest.mark.asyncio
async def test_close_during_active_turn_is_idempotent_and_cannot_restore_readiness():
    session, transport = await open_session()
    entered = asyncio.Event()

    async def see_delta(_):
        entered.set()

    running = await start_turn(session, transport, see_delta)
    transport.deliver({"id": 3, "result": {"turn": {"id": "turn_fixture"}}})
    transport.deliver(turn_event("item/agentMessage/delta", delta="working"))
    await asyncio.wait_for(entered.wait(), timeout=2)
    await session.aclose()
    with pytest.raises(CodexProtocolError, match="ended with unfinished work"):
        await running
    await session.aclose()
    assert transport.closed == 1
    assert not await session.interrupt()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("thread_id", "state"),
    [("thread_fixture", "active"), ("elsewhere", "idle"), ("thread_fixture", "idle")],
)
async def test_resume_checks_identity_and_idle_status_without_replaying_input(
    thread_id, state
):
    session, transport = await initialize()
    resumed = asyncio.create_task(
        session.open_thread(resume_thread_id="thread_fixture")
    )
    request = await transport.next_sent()
    assert request["method"] == "thread/resume"
    assert request["params"]["excludeTurns"] is True
    assert request["params"]["threadId"] == "thread_fixture"
    transport.deliver(
        {
            "id": 2,
            "result": protected_thread({"id": thread_id, "status": {"type": state}}),
        }
    )
    if thread_id == "thread_fixture" and state == "idle":
        assert await resumed == "thread_fixture"
    else:
        with pytest.raises(CodexProtocolError, match="verified idle"):
            await resumed
    assert transport.sent.empty()
    await session.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "policy", "reviewer"),
    [
        (CodexApprovalMode.ASK, "on-request", "user"),
        (CodexApprovalMode.AUTO, "on-request", "auto_review"),
        (CodexApprovalMode.BYPASS, "never", "user"),
    ],
)
async def test_pinned_native_mode_mapping_does_not_enable_protected_text_effects(
    mode,
    policy,
    reviewer,
):
    assert NATIVE_APPROVAL_PARAMETERS[mode].rpc_fields() == {
        "approvalPolicy": policy,
        "approvalsReviewer": reviewer,
    }
    session, transport = await initialize()
    with pytest.raises(CodexProtocolError, match="tool approval modes are unavailable"):
        await session.open_thread(model="fixture-model", approval_mode=mode)
    assert transport.sent.empty()
    await session.aclose()

    session, transport = await open_session()
    with pytest.raises(CodexProtocolError, match="tool approval modes are unavailable"):
        await session.run_turn("Text fixture", approval_mode=mode)
    assert transport.sent.empty()
    await session.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("approvalPolicy", "on-request"),
        ("approvalsReviewer", "auto_review"),
        ("approvalsReviewer", None),
        ("sandbox", {"type": "readOnly", "networkAccess": True}),
        ("sandbox", {"type": "externalSandbox", "networkAccess": "restricted"}),
    ],
)
async def test_native_thread_must_acknowledge_the_protected_policy(field, value):
    session, transport = await initialize()
    opening = asyncio.create_task(session.open_thread(model="fixture-model"))
    await transport.next_sent()
    result = protected_thread({"id": "thread_fixture"})
    result[field] = value
    transport.deliver({"id": 2, "result": result})
    with pytest.raises(CodexProtocolError, match="protected thread policy"):
        await opening
    with pytest.raises(CodexProtocolError, match="required state"):
        await session.run_turn("Must not start")
    assert transport.sent.empty()
    await session.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "frame",
    [b"", b'{"id":3,"id":4,"result":{"sensitive":"opaque"}}\n', b"invalid line\n"],
)
async def test_unfinished_or_malformed_connection_cannot_start_another_turn(frame):
    session, transport = await open_session()
    running = await start_turn(session, transport)
    transport.deliver({"id": 3, "result": {"turn": {"id": "turn_fixture"}}})
    transport.incoming.put_nowait(frame)
    with pytest.raises(CodexProtocolError) as error:
        await running
    assert "opaque" not in str(error.value)
    with pytest.raises(CodexProtocolError, match="required state"):
        await session.run_turn("Do not replay after disconnect")
    assert transport.sent.empty()
    await session.aclose()


@pytest.mark.asyncio
async def test_unverified_native_tool_event_fails_closed():
    session, transport = await open_session()
    running = await start_turn(session, transport)
    transport.deliver({"id": 3, "result": {"turn": {"id": "turn_fixture"}}})
    transport.deliver(
        turn_event(
            "item/completed",
            item={"type": "commandExecution", "aggregatedOutput": "raw server output"},
        )
    )
    transport.deliver(complete())
    with pytest.raises(
        CodexProtocolError, match="Unverified native Codex tool event"
    ) as error:
        await running
    assert "raw server output" not in str(error.value)
    with pytest.raises(CodexProtocolError, match="required state"):
        await session.run_turn("Do not continue unsafe work")
    await session.aclose()


@pytest.mark.asyncio
async def test_runtime_endpoint_reports_codex_blockers_without_probing_external_processes(
    monkeypatch,
):
    pi = {
        "backend": "pi",
        "expected_version": "1.5.2",
        "state": "ready",
        "version": "1.5.2",
        "protocol": 1,
    }
    monkeypatch.setattr(
        agent_management,
        "get_platform_runtime",
        lambda: SimpleNamespace(probe=AsyncMock(return_value=pi)),
    )
    app = SimpleNamespace(state=SimpleNamespace())
    request = Request({"type": "http", "app": app})
    status = agent_management.AgentRuntimeStatus.model_validate(
        await agent_management.runtime_status(request, {})
    )
    assert status.backend == "pi" and status.state == "ready"
    codex = status.external_backends[0]
    assert codex.state == "unavailable" and codex.routable is False
    assert status.model_dump(mode="json")["external_backends"][0]["approval_modes"] == {
        "ask": False,
        "auto": False,
        "bypass": False,
    }
    assert set(codex.blockers) == {
        "managed_task_factory_unavailable",
        "registered_workspace_tool_policy_unavailable",
        "metered_function_continuation_unavailable",
        "persistent_thread_recovery_unavailable",
    }
    app.state.cloud_codex_runtime = SimpleNamespace(
        options=AsyncMock(
            return_value=SimpleNamespace(approval_modes=["ask", "bypass"])
        )
    )
    monkeypatch.setattr(agent_management.database, "async_session", lambda: AsyncMock())
    verified = agent_management.AgentRuntimeStatus.model_validate(
        await agent_management.runtime_status(request, {})
    ).external_backends[0]
    assert verified.state == "ready" and verified.routable is True
    assert verified.model_dump(mode="json")["approval_modes"] == {
        "ask": True,
        "auto": False,
        "bypass": True,
    }
    assert verified.blockers == ["persistent_thread_recovery_unavailable"]
