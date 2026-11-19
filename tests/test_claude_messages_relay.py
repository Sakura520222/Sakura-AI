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
    ClaudeMessagesRejected,
    ClaudeMessagesRelay,
    ClaudeReadInvocation,
    ClaudeReadTool,
)
from sandboxer.tests import claude_native_approval_fixture as native
from tests.test_billing_usage_attribution import fund_and_price
from tests.test_billing_usage_attribution import sql_runtime as runtime_fixture
from tests.test_unified_client_fallback import _candidate

sql_runtime = runtime_fixture

_SCOPE = BillingContext(1, "claude-fixture-operation", "chat", {"chat_turn_id": 42})
_TOOL = ClaudeReadTool(
    native._TOOL,
    "Add two fixture integers.",
    {
        "type": "object",
        "properties": {"left": {"type": "integer"}, "right": {"type": "integer"}},
        "required": ["left", "right"],
        "additionalProperties": False,
    },
)
_CALL = ClaudeReadInvocation(native._TOOL_USE, _TOOL.name, native._INPUT.copy())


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


def _relay(candidate, live, *, read_tool=_TOOL):
    return ClaudeMessagesRelay(
        execution_id="trusted-chat-turn-42",
        billing=_SCOPE,
        candidate=candidate,
        check_live=live,
        cancel_event=asyncio.Event(),
        read_tool=read_tool,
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
        return str(call.arguments["left"] + call.arguments["right"])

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
                await relay.execute_read(_CALL, effect)
            forged = replace(_CALL, arguments={"left": 99, "right": 23})
            with pytest.raises(ClaudeMessagesRejected, match="does not match"):
                await relay.authorize_read(forged, decide)
            assert await relay.authorize_read(_CALL, decide) is allow
            with pytest.raises(ClaudeMessagesRejected, match="already used"):
                await relay.authorize_read(_CALL, decide)
            if allow:
                result = await relay.execute_read(_CALL, effect)
                assert result == native._OUTPUT
            else:
                result = "Tool execution was not approved."
            with pytest.raises(ClaudeMessagesRejected, match="not authorized"):
                await relay.execute_read(_CALL, effect)
            with pytest.raises(ClaudeMessagesRejected, match="authorized result"):
                await relay.continuation(
                    _CALL,
                    result="changed",
                    denied=not allow,
                    client=client,
                    emit=emit,
                )
            await relay.continuation(
                _CALL,
                result=result,
                denied=not allow,
                client=client,
                emit=emit,
            )
            with pytest.raises(ClaudeMessagesRejected, match="already used"):
                await relay.continuation(
                    _CALL,
                    result=result,
                    denied=not allow,
                    client=client,
                    emit=emit,
                )

    assert len(approved) == 1 and effects == ([_CALL] if allow else [])
    assert len(payloads) == 2
    initial, continuation = payloads
    assert initial["tools"] == continuation["tools"]
    assert initial["tool_choice"] == {"type": "auto", "disable_parallel_tool_use": True}
    assert continuation["tool_choice"] == {"type": "none"}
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
                    "content": result,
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
            pytest.raises(ClaudeMessagesRejected, match="terminal|first-leg usage"),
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
            assert await relay.authorize_read(_CALL, approve)
            active = False
            with pytest.raises(ReviewCancelledError):
                await relay.execute_read(_CALL, pytest.fail)
