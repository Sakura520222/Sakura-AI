"""App-side Claude Messages metering and exact read authorization."""

import asyncio
import json
from dataclasses import replace

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.core.ai_protocol.errors import ReviewCancelledError
from backend.core.ai_protocol.models import ProtocolFamily
from backend.models.ai_usage_models import AIUsageRecord
from backend.models.billing_models import BillingCallAttempt, BillingUsageCharge
from backend.services.billing_context import BillingContext, bind_billing_context
from backend.services.billing_service import BillingError, BillingService
from backend.services.claude_messages_relay import (
    CLAUDE_TOOL_DENIAL,
    ClaudeMessagesRejected,
    ClaudeMessagesRelay,
    ClaudeToolInvocation,
    ClaudeToolResult,
    ClaudeToolSpec,
)
from backend.services.claude_tool_control import SERVER_NAME, ClaudeToolControl
from sandboxer.tests import claude_native_approval_fixture as native
from tests.test_billing_usage_attribution import fund_and_price
from tests.test_billing_usage_attribution import sql_runtime as runtime_fixture
from tests.test_unified_client_fallback import _candidate

sql_runtime = runtime_fixture

_SCOPE = BillingContext(1, "claude-fixture-operation", "chat", {"chat_turn_id": 42})
_TOOL = ClaudeToolSpec(
    native._TOOL,
    "Add two fixture integers.",
    {
        "type": "object",
        "properties": {"left": {"type": "integer"}, "right": {"type": "integer"}},
        "required": ["left", "right"],
        "additionalProperties": False,
    },
)
_CALL = ClaudeToolInvocation(native._TOOL_USE, _TOOL.name, native._INPUT.copy())


async def _setup(sql_runtime):
    factory, engine, _ = sql_runtime
    route = _candidate(
        ProtocolFamily.ANTHROPIC_NATIVE,
        native._MODEL,
        account_id="fixture-anthropic-account",
        credential="fixture-provider-secret",
    )
    route = replace(route, endpoint=replace(route.endpoint, chat_path="messages"))
    price = await fund_and_price(
        factory, provider=route.provider.id, model=native._MODEL
    )
    async with factory() as db:
        profile = await BillingService(db).publish_price(
            route.provider.id,
            native._MODEL,
            "chat",
            price,
            actor_id=1,
            account_id=route.account_id,
        )
        await db.commit()
    return route, engine, profile.id


class _SSE(httpx.AsyncByteStream):
    def __init__(self, frames):
        self.frames = frames

    async def __aiter__(self):
        for event in self.frames:
            prefix = f"event: {event['type']}\r\ndata: ".encode()
            yield prefix + json.dumps(event).encode() + b"\r\n\r\n"


async def _nothing(_):
    pass


def _relay(candidate, live, *, tools=(_TOOL,)):
    return ClaudeMessagesRelay(
        execution_id="trusted-chat-turn-42",
        billing=_SCOPE,
        candidate=candidate,
        check_live=live,
        cancel_event=asyncio.Event(),
        tools=tools,
        read_timeout=1,
    )


@pytest.mark.parametrize("allow", [True, False])
@pytest.mark.asyncio
async def test_fixture_read_is_fenced_and_both_actual_legs_are_metered(
    sql_runtime, allow
):
    candidate, engine, profile_id = await _setup(sql_runtime)
    payloads = []
    approved = []
    effects = []
    emitted = []

    async def live():
        return True

    async def decide(call):
        approved.append(call)
        call.arguments["left"] = 999
        return allow

    async def effect(call):
        effects.append(call)
        return ClaudeToolResult(
            call.tool_use_id, str(call.arguments["left"] + call.arguments["right"])
        )

    async def emit(event):
        if event.get("content_block", {}).get("type") == "tool_use":
            with Session(engine) as db:
                usage = db.scalars(select(AIUsageRecord)).one()
                assert usage.usage_complete and usage.output_tokens == 3
        emitted.append(event)

    async def upstream(request):
        assert request.url == "https://example.test/v1/messages"
        assert request.headers["x-api-key"] == "fixture-provider-secret"
        with Session(engine) as db:
            states = sorted(db.scalars(select(BillingCallAttempt.state)))
            assert states == ["started", *(["usage_known"] * len(payloads))]
        events = list(native._events(len(payloads), allow))
        payloads.append(json.loads(await request.aread()))
        return httpx.Response(
            200, headers={"Content-Type": "text/event-stream"}, stream=_SSE(events)
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        with bind_billing_context(_SCOPE):
            relay = _relay(candidate, live)
            await relay.initial(native._PROMPT, client=client, emit=emit)
            replacement = _relay(candidate, live)
            with pytest.raises(BillingError) as replay:
                await replacement.initial(native._PROMPT, client=client, emit=emit)
            assert replay.value.code == "duplicate_actual_request"
            with pytest.raises(ClaudeMessagesRejected, match="not authorized"):
                await relay.execute_tool(_CALL, effect)
            forged = replace(_CALL, arguments={"left": 99, "right": 23})
            with pytest.raises(ClaudeMessagesRejected, match="does not match"):
                await relay.authorize_tool(forged, decide)
            assert await relay.authorize_tool(_CALL, decide) is allow
            with pytest.raises(ClaudeMessagesRejected, match="already used"):
                await relay.authorize_tool(_CALL, decide)
            if allow:
                result = await relay.execute_tool(_CALL, effect)
                assert result.content == native._OUTPUT
            else:
                result = ClaudeToolResult(
                    _CALL.tool_use_id, CLAUDE_TOOL_DENIAL, is_error=True
                )
            with pytest.raises(ClaudeMessagesRejected, match="not authorized"):
                await relay.execute_tool(_CALL, effect)
            with pytest.raises(ClaudeMessagesRejected, match="authorized results"):
                await relay.continuation(
                    [replace(result, content="changed")],
                    client=client,
                    emit=emit,
                )
            await relay.continuation(
                [result],
                client=client,
                emit=emit,
            )
            with pytest.raises(ClaudeMessagesRejected, match="authorized results"):
                await relay.continuation(
                    [result],
                    client=client,
                    emit=emit,
                )

    assert len(approved) == 1 and effects == ([_CALL] if allow else [])
    assert len(payloads) == 2
    initial, continuation = payloads
    assert initial["tools"] == continuation["tools"]
    assert initial["tool_choice"] == continuation["tool_choice"] == {"type": "auto"}
    assert continuation["messages"] == [
        *initial["messages"],
        {
            "role": "assistant",
            "content": [
                {
                    "type": "tool_use",
                    "name": _CALL.name,
                    "id": _CALL.tool_use_id,
                    "input": _CALL.arguments,
                }
            ],
        },
        {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": _CALL.tool_use_id,
                    "content": result.content,
                    "is_error": not allow,
                }
            ],
        },
    ]
    assert [event["type"] for event in emitted].count("message_stop") == 2
    assert native._ANSWERS[allow] in [
        event.get("delta", {}).get("text") for event in emitted
    ]
    with Session(engine) as db:
        attempts = db.scalars(select(BillingCallAttempt)).all()
        rows = db.scalars(select(AIUsageRecord).order_by(AIUsageRecord.id)).all()
        charges = db.scalars(select(BillingUsageCharge)).all()
        assert len(attempts) == len(rows) == len(charges) == 2
        assert [(row.input_tokens, row.output_tokens) for row in rows] == native._COUNTS
        assert {attempt.call_id for attempt in attempts} == {
            row.actual_call_id for row in rows
        }
        assert {charge.usage_record_key for charge in charges} == {
            row.record_key for row in rows
        }
        assert all(
            attempt.price_profile_id == profile_id
            and attempt.account_id == candidate.account_id
            for attempt in attempts
        )


@pytest.mark.parametrize("problem", ["truncated", "missing_counter"])
@pytest.mark.asyncio
async def test_incomplete_tool_never_escapes_and_partial_usage_is_kept(
    sql_runtime, problem
):
    candidate, engine, _ = await _setup(sql_runtime)
    events = []

    async def live():
        return True

    async def emit(event):
        events.append(event)

    async def upstream(_):
        frames = list(native._events(0, True))
        if problem == "truncated":
            frames.pop()
        else:
            del frames[0]["message"]["usage"]["cache_read_input_tokens"]
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            stream=_SSE(frames),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        with (
            bind_billing_context(_SCOPE),
            pytest.raises(ClaudeMessagesRejected, match="terminal|complete usage"),
        ):
            await _relay(candidate, live).initial(
                native._PROMPT, client=client, emit=emit
            )
    assert [event.get("type") for event in events] == ["message_start"]
    with Session(engine) as db:
        usage = db.scalars(select(AIUsageRecord)).one()
        assert (usage.input_tokens, usage.output_tokens) == native._COUNTS[0]
        assert usage.usage_complete is False
        assert usage.outcome == ("failed" if problem == "truncated" else "completed")


@pytest.mark.asyncio
async def test_scope_revocation_between_permission_and_tool_effect(sql_runtime):
    candidate, _, _ = await _setup(sql_runtime)
    active = True

    async def live():
        return active

    async def approve(_):
        return True

    async def upstream(_):
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            stream=_SSE(native._events(0, True)),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        with bind_billing_context(_SCOPE):
            relay = _relay(candidate, live)
            await relay.initial(native._PROMPT, client=client, emit=_nothing)
            assert await relay.authorize_tool(_CALL, approve)
            active = False
            with pytest.raises(ReviewCancelledError):
                await relay.execute_tool(_CALL, pytest.fail)


def _tool_round(index, *calls):
    events = list(native._events(0, True))
    events[0]["message"]["id"] = f"msg_fixture_{index}"
    if not calls:
        terminal = list(native._events(1, True))
        terminal[0]["message"]["id"] = f"msg_fixture_{index}"
        return terminal
    result = events[:1]
    for block, call in enumerate(calls):
        result.extend(
            [
                {
                    "type": "content_block_start",
                    "index": block,
                    "content_block": {
                        "type": "tool_use",
                        "name": call.name,
                        "id": call.tool_use_id,
                        "input": {},
                    },
                },
                {
                    "type": "content_block_delta",
                    "index": block,
                    "delta": {
                        "type": "input_json_delta",
                        "partial_json": json.dumps(call.arguments),
                    },
                },
                {"type": "content_block_stop", "index": block},
            ]
        )
    return [*result, *events[-2:]]


@pytest.mark.asyncio
async def test_native_tool_batch_and_followup_require_each_persisted_result(sql_runtime):
    candidate, engine, _ = await _setup(sql_runtime)
    second_tool = replace(_TOOL, name="mcp__sakura_fixture__check")
    second = ClaudeToolInvocation("toolu_fixture_second", second_tool.name, _CALL.arguments)
    third = replace(_CALL, tool_use_id="toolu_fixture_third")
    frames = [_tool_round(1, _CALL, second), _tool_round(2, third), _tool_round(3)]
    requests = []
    effects = []

    async def live():
        return True

    async def allow(_):
        return True

    async def deny(_):
        return False

    async def upstream(request):
        frame = frames[len(requests)]
        requests.append(json.loads(await request.aread()))
        return httpx.Response(
            200, headers={"Content-Type": "text/event-stream"}, stream=_SSE(frame)
        )

    async def emit(event):
        if event.get("content_block", {}).get("type") != "tool_use":
            return
        with Session(engine) as db:
            rows = db.scalars(select(AIUsageRecord)).all()
            assert len(rows) == len(requests) and rows[-1].usage_complete

    async def effect(call):
        effects.append(call.tool_use_id)
        return ClaudeToolResult(call.tool_use_id, f"result for {call.tool_use_id}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        with bind_billing_context(_SCOPE):
            relay = _relay(candidate, live, tools=(_TOOL, second_tool))
            await relay.initial(native._PROMPT, client=client, emit=emit)
            await relay.authorize_tool(_CALL, allow)
            await relay.authorize_tool(second, deny)
            first_result = await relay.execute_tool(_CALL, effect)
            refusal = ClaudeToolResult(second.tool_use_id, CLAUDE_TOOL_DENIAL, True)
            with pytest.raises(ClaudeMessagesRejected, match="authorized results"):
                await relay.continuation([first_result], client=client, emit=emit)
            with pytest.raises(ClaudeMessagesRejected, match="Invalid.*continuation"):
                await relay.continuation(
                    [first_result, first_result, refusal], client=client, emit=emit
                )
            await relay.continuation([refusal, first_result], client=client, emit=emit)
            with pytest.raises(ClaudeMessagesRejected, match="does not match"):
                await relay.authorize_tool(_CALL, allow)
            await relay.authorize_tool(third, allow)
            last = await relay.execute_tool(third, effect)
            await relay.continuation([last], client=client, emit=emit)

    assert effects == [_CALL.tool_use_id, third.tool_use_id]
    assert [len(request["messages"]) for request in requests] == [1, 3, 5]
    assert [tool["name"] for tool in requests[-1]["tools"]] == [_TOOL.name, second_tool.name]
    first_outputs = requests[-1]["messages"][2]["content"]
    assert [output["tool_use_id"] for output in first_outputs] == [
        _CALL.tool_use_id, second.tool_use_id,
    ]
    assert [output["is_error"] for output in first_outputs] == [False, True]
    with Session(engine) as db:
        rows = db.scalars(select(AIUsageRecord)).all()
        assert len(rows) == len({row.actual_call_id for row in rows}) == 3


@pytest.mark.asyncio
async def test_duplicate_native_tool_id_in_later_turn_never_reaches_executor(sql_runtime):
    candidate, engine, _ = await _setup(sql_runtime)
    emitted = []

    async def live():
        return True

    async def allow(_):
        return True

    async def upstream(_):
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            stream=_SSE(_tool_round(1, _CALL)),
        )

    async def emit(event):
        emitted.append(event["type"])

    async def effect(call):
        return ClaudeToolResult(call.tool_use_id, "observed result")

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        with bind_billing_context(_SCOPE):
            relay = _relay(candidate, live)
            await relay.initial(native._PROMPT, client=client, emit=emit)
            await relay.authorize_tool(_CALL, allow)
            output = await relay.execute_tool(_CALL, effect)
            assert emitted[-1] == "message_stop"
            emitted.clear()
            with pytest.raises(ClaudeMessagesRejected, match="tool call was already used"):
                await relay.continuation([output], client=client, emit=emit)
            assert emitted == ["message_start"]
            with pytest.raises(ClaudeMessagesRejected, match="does not match"):
                await relay.execute_tool(_CALL, pytest.fail)

    with Session(engine) as db:
        rows = db.scalars(select(AIUsageRecord)).all()
        assert len(rows) == 2 and all(row.usage_complete for row in rows)


@pytest.mark.asyncio
async def test_native_mcp_dispatch_requires_exact_permission_and_single_effect(sql_runtime):
    candidate, _, _ = await _setup(sql_runtime)
    tool = replace(_TOOL, name=f"mcp__{SERVER_NAME}__add")
    call = replace(_CALL, name=tool.name)
    requests = []
    effects = []

    async def live():
        return True

    async def approve(invocation):
        assert invocation == call
        return True

    async def execute(invocation):
        effects.append(invocation)
        return ClaudeToolResult(invocation.tool_use_id, "tool observed")

    async def upstream(request):
        events = _tool_round(1, call) if not requests else _tool_round(2)
        requests.append(json.loads(await request.aread()))
        return httpx.Response(
            200, headers={"Content-Type": "text/event-stream"}, stream=_SSE(events)
        )

    def control_frame(request_id, request):
        return {
            "type": "control_request",
            "request_id": request_id,
            "request": request,
        }

    def mcp(request_id, method, params, *, server=SERVER_NAME):
        message = {"jsonrpc": "2.0", "method": method, "params": params}
        if method != "notifications/initialized":
            message["id"] = request_id
        return control_frame(
            request_id,
            {"subtype": "mcp_message", "server_name": server, "message": message},
        )

    initial = {
        "model": native._MODEL,
        "stream": True,
        "system": "native data must stay in the controller",
        "tools": [{"name": tool.name}],
        "messages": [{"role": "user", "content": native._PROMPT}],
    }
    invoke = {"name": "add", "arguments": call.arguments}
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        with bind_billing_context(_SCOPE):
            relay = _relay(candidate, live, tools=(tool,))
            control = ClaudeToolControl(relay, mode="default", execute=execute, decide=approve)
            await control.reply(mcp("init", "initialize", {"protocolVersion": "2025-03-26"}))
            await control.reply(mcp("ready", "notifications/initialized", {}))
            listing = await control.reply(mcp("list", "tools/list", {}))
            assert listing["response"]["response"]["mcp_response"]["result"]["tools"] == [
                {"name": "add", "description": tool.description, "inputSchema": tool.input_schema}
            ]
            await relay.forward_native_request(
                initial, prompt=native._PROMPT, client=client, emit=_nothing
            )
            with pytest.raises(ClaudeMessagesRejected, match="not authorized"):
                await control.reply(mcp("before", "tools/call", invoke))
            with pytest.raises(ClaudeMessagesRejected, match="outside its scope"):
                await control.reply(mcp("wrong-server", "tools/call", invoke, server="other"))
            permission = {
                "subtype": "can_use_tool", "tool_use_id": call.tool_use_id,
                "tool_name": call.name, "input": call.arguments,
            }
            with pytest.raises(ClaudeMessagesRejected, match="does not match"):
                await control.reply(
                    control_frame("changed-args", {**permission, "input": {"left": 100}})
                )
            await control.reply(control_frame("approve", permission))
            use = mcp("use", "tools/call", invoke)
            response = await control.reply(use)
            with pytest.raises(ClaudeMessagesRejected, match="already used"):
                await control.reply(use)
            wire_result = response["response"]["response"]["mcp_response"]["result"]
            continued = {
                **initial,
                "messages": [
                    *initial["messages"],
                    {"role": "user", "content": [
                        {"type": "tool_result", "tool_use_id": call.tool_use_id,
                         "content": wire_result["content"]},
                        {"type": "text", "text": "native-only reminder"},
                    ]},
                ],
            }
            await relay.forward_native_request(
                continued, prompt=native._PROMPT, client=client, emit=_nothing
            )

    assert effects == [call]
    assert len(requests) == 2 and all("system" not in request for request in requests)
    assert requests[-1]["messages"][-1]["content"] == [
        {"type": "tool_result", "tool_use_id": call.tool_use_id,
         "content": "tool observed", "is_error": False}
    ]
