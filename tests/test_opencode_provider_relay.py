"""Verify OpenCode native prompts cross the existing provider billing boundary."""

import asyncio
import json
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.core.ai_protocol.errors import ReviewCancelledError
from backend.core.ai_protocol.models import ProtocolFamily
from backend.models.ai_usage_models import AIUsageRecord
from backend.models.billing_models import BillingCallAttempt
from backend.services.billing_context import BillingContext, bind_billing_context
from backend.services.billing_service import BillingError, BillingService
from backend.services.opencode_acp_contract import OpenCodeError
from backend.services.opencode_provider_relay import OpenCodeProviderCall
from tests.test_billing_usage_attribution import fund_and_price
from tests.test_billing_usage_attribution import sql_runtime as _sql_runtime
from tests.test_unified_client_fallback import _candidate

sql_runtime = _sql_runtime

_MODEL = "provider-model"
_CONTEXT = BillingContext(1, "opencode-fixture", "agent", {"agent_task_id": 18})
_PROMPT = {
    "model": "selected",
    "stream": True,
    "max_tokens": 12,
    "stream_options": {"include_usage": True},
    "messages": [
        {"role": "system", "content": "Fixture instruction."},
        {"role": "user", "content": [{"type": "text", "text": "Read the symbol."}]},
    ],
}


class _Stream(httpx.AsyncByteStream):
    def __init__(self, include_usage):
        self.include_usage = include_usage

    async def __aiter__(self):
        yield b": model progress without a semantic event\n\n"
        envelopes = [{"choices": [{"delta": {"content": "Symbol found"}}]}]
        envelopes.append({"choices": [{"delta": {}, "finish_reason": "stop"}]})
        if self.include_usage:
            envelopes.append(
                {
                    "choices": [],
                    "usage": {
                        "prompt_tokens": 19,
                        "completion_tokens": 5,
                        "prompt_tokens_details": {"cached_tokens": 0},
                    },
                }
            )
        for frame in envelopes:
            yield b"data: " + json.dumps(frame).encode() + b"\n\n"
        yield b"data: [DONE]\n\n"


async def _allowed():
    return True


async def _denied():
    return False


def _call(candidate, invocation=None, check_live=_allowed):
    return OpenCodeProviderCall(
        candidate,
        invocation_id=invocation or uuid4(),
        billing=_CONTEXT,
        check_live=check_live,
        cancel_event=asyncio.Event(),
        read_idle=1.0,
    )


def _route():
    return _candidate(
        ProtocolFamily.OPENAI_COMPATIBLE,
        _MODEL,
        account_id="fixture-opencode-account",
        credential="fixture-not-a-real-credential",
    )


async def _price(factory, candidate):
    config = await fund_and_price(factory, provider=candidate.provider.id, model=_MODEL)
    async with factory() as db:
        await BillingService(db).publish_price(
            candidate.provider.id,
            _MODEL,
            "chat",
            config,
            account_id=candidate.account_id,
            actor_id=1,
        )
        await db.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("reported", [True, False])
async def test_provider_attempt_is_durable_before_terminal_and_never_replayed(
    sql_runtime, reported
):
    factory, engine, _ = sql_runtime
    candidate = _route()
    await _price(factory, candidate)
    invocation = uuid4()
    call = _call(candidate, invocation)
    observed = []
    progress = []
    sends = 0

    def upstream(request):
        nonlocal sends
        sends += 1
        assert request.url == httpx.URL(
            candidate.endpoint.base_url + candidate.endpoint.chat_path
        )
        body = json.loads(request.content)
        assert body["model"] == _MODEL
        assert body["messages"][1]["content"] == "Read the symbol."
        assert body["stream_options"] == {"include_usage": True}
        with Session(engine) as db:
            attempt = db.scalars(select(BillingCallAttempt)).one()
            assert attempt.call_id == call.call_id
            assert (
                attempt.account_id == candidate.account_id
                and attempt.state == "started"
            )
        return httpx.Response(
            200,
            stream=_Stream(reported),
            headers={"content-type": "text/event-stream"},
        )

    async def emit(frame):
        observed.append(frame)
        if b"finish_reason" not in frame or b'finish_reason": null' in frame:
            return
        with Session(engine) as db:
            attempt = db.scalars(select(BillingCallAttempt)).one()
            usage = db.scalars(select(AIUsageRecord)).one()
            assert attempt.state == (
                "usage_known" if reported else "pending_reconciliation"
            )
            assert usage.usage_complete is reported
            assert usage.input_tokens == (19 if reported else None)

    async def on_read():
        progress.append(len(observed))

    with bind_billing_context(_CONTEXT):
        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as http:
            await call.run(_PROMPT, client=http, emit=emit, emit_read_progress=on_read)
            with pytest.raises(
                OpenCodeError, match="opencode_provider_call_already_used"
            ):
                await call.run(_PROMPT, client=http, emit=emit)
            with pytest.raises(BillingError) as duplicate:
                restarted = _call(candidate, invocation)
                await restarted.run(_PROMPT, client=http, emit=emit)
    assert duplicate.value.code == "duplicate_actual_request"
    assert sends == 1
    assert progress[:2] == [0, 0]
    assert len(progress) == (5 if reported else 4)
    assert observed[0].startswith(b"data: ") and b"Symbol found" in observed[0]
    assert observed[-1] == b"data: [DONE]\n\n"
    assert any(b"prompt_tokens" in frame for frame in observed) is reported


@pytest.mark.asyncio
async def test_invalid_guest_config_and_revoked_lease_do_not_contact_provider(
    sql_runtime,
):
    _, engine, _ = sql_runtime
    candidate = _route()

    def upstream(_):
        pytest.fail("Rejected scope must not send a provider request")

    async def emit(_):
        pytest.fail("Rejected scope must not emit any provider response")

    with bind_billing_context(_CONTEXT):
        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as http:
            with pytest.raises(OpenCodeError, match="opencode_provider_request_denied"):
                await _call(candidate).run(
                    {**_PROMPT, "tools": []}, client=http, emit=emit
                )
            with pytest.raises(OpenCodeError, match="opencode_provider_message_denied"):
                await _call(candidate).run(
                    {**_PROMPT, "messages": [{"role": "tool", "content": "private"}]},
                    client=http,
                    emit=emit,
                )
            with pytest.raises(ReviewCancelledError):
                await _call(candidate, check_live=_denied).run(
                    _PROMPT, client=http, emit=emit
                )
    with Session(engine) as db:
        assert not db.scalars(select(BillingCallAttempt)).all()
