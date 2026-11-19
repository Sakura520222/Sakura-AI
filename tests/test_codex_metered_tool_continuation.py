"""Meter the strict native one-tool transcript without enabling a product route."""

from __future__ import annotations

import asyncio
from contextlib import aclosing
from copy import deepcopy
from types import SimpleNamespace
from uuid import NAMESPACE_URL, uuid5

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.core.ai_protocol.errors import ReviewCancelledError
from backend.models.billing_models import BillingOperation, BillingReservationEvent
from backend.services.billing_context import BillingContext, bind_billing_context
from backend.services.billing_service import BillingError, BillingService
from backend.services.codex_provider_control import (
    CodexProviderControl,
    RegisteredCodexSession,
)
from backend.services.codex_responses_meter import (
    CodexResponsesCall,
    CodexResponsesIdentity,
    CodexResponsesRejected,
)
from sandboxer.src.sakura_ai_sandboxer.codex_enrollment import codex_provider_call_id
from sandboxer.tests.codex_continuation_contract import ContinuationRejected
from sandboxer.tests.integration.test_codex_native_dynamic_tool_contract import (
    _ARGUMENTS,
    _CALL_ID,
    _MODEL,
    _OUTPUT,
    _PROVIDER_CALL,
    _TOOL,
    _TOOL_SPEC,
    _USER_PROMPT,
    _FixtureProvider,
    _response_events,
    exercise_pinned_codex_dynamic_fixture,
)
from tests.test_billing_usage_attribution import fund_and_price
from tests.test_codex_responses_meter import _upstream_candidate
from tests.test_codex_responses_meter import evidence as evidence_fixture
from tests.test_codex_responses_meter import (
    sql_runtime as runtime_fixture,
)

evidence = evidence_fixture
sql_runtime = runtime_fixture

_CONTEXT = BillingContext(1, "codex-tool-fixture", "agent", {"agent_task_id": 73})
_TASK = _CONTEXT.source["agent_task_id"]
_ROUND = 4
_SESSION = uuid5(
    NAMESPACE_URL,
    f"sakura:codex-session:{_CONTEXT.operation_id}:{_TASK}:{_ROUND}",
).hex
_THREAD = "thread-fixture"
_TURN = "turn-fixture"
_ACCOUNT = "codex-test-account"
_PROVIDER = "provider"
_OUTPUT_ID = "fco_01234567-abcd-7123-8123-123456abcdef"
_USAGE = [(14, 6), (14, 6)]
_CONTINUATION_CALL_ID = uuid5(
    NAMESPACE_URL, f"sakura:codex-call:{_TASK}:{_ROUND}:{_SESSION}:tool-continuation"
).hex


def _provider_identity(index):
    return CodexResponsesIdentity(
        _TASK,
        _SESSION,
        _CONTINUATION_CALL_ID
        if index == 2
        else codex_provider_call_id(_TASK, _ROUND, _SESSION),
        _MODEL,
    )


def _durable_id(index):
    identity = _provider_identity(index)
    return str(
        uuid5(
            NAMESPACE_URL,
            f"sakura:codex-responses:{_CONTEXT.operation_id}:{identity.task_id}"
            f":{identity.session_id}:{identity.request_id}",
        )
    )


class _MeteredProvider(_FixtureProvider):
    def __init__(self, evidence, engine):
        super().__init__()
        self.evidence = evidence
        self.engine = engine
        self.cancel = asyncio.Event()
        self.live = True
        self.sends = []
        self.terminal = []

    async def check_live(self):
        return self.live

    def attempt(self, index):
        identity = _provider_identity(index)
        return CodexResponsesCall(
            identity,
            billing=_CONTEXT,
            provider_id=_PROVIDER,
            account_id=_ACCOUNT,
            check_live=self.check_live,
            cancel_event=self.cancel,
        )

    async def responses(self, index):
        async def open_provider():
            attempts, _, _ = self.evidence()
            staged = next(row for row in attempts if row.call_id == _durable_id(index))
            assert staged.state == "started" and staged.price_snapshot is not None
            assert (staged.operation_id, staged.account_id, staged.model_id) == (
                _CONTEXT.operation_id,
                _ACCOUNT,
                _MODEL,
            )
            with Session(self.engine) as session:
                operation = session.get(BillingOperation, _CONTEXT.operation_id)
                reservation = session.scalar(
                    select(BillingReservationEvent)
                    .where(
                        BillingReservationEvent.operation_id == operation.operation_id,
                        BillingReservationEvent.kind == "reserve",
                    )
                    .limit(1)
                )
                assert reservation.delta_units > 0 and operation.reserve_units > 0
            self.sends.append(index)
            async with aclosing(self.frames(index)) as frames:
                async for event in frames:
                    yield event

        delivered = []

        async def emit(event):
            if event["type"] == "response.completed":
                attempts, _, charges = self.evidence()
                finished = next(
                    row for row in attempts if row.call_id == _durable_id(index)
                )
                if finished.state != "usage_known" or not any(
                    charge.usage_record_key == finished.usage_record_key
                    for charge in charges
                ):
                    raise CodexResponsesRejected("Fixture requires known settled usage")
                self.terminal.append(index)
            delivered.append(event)

        with bind_billing_context(_CONTEXT):
            await self.attempt(index).run(
                _provider_identity(index), open_frames=open_provider, emit=emit
            )
        return delivered

    @staticmethod
    async def frames(index):
        for event in _response_events(index):
            yield event


@pytest_asyncio.fixture
async def provider(sql_runtime, evidence):
    factory, engine, _ = sql_runtime
    price = await fund_and_price(factory, provider=_PROVIDER, model=_MODEL)
    async with factory() as session:
        await BillingService(session).publish_price(
            _PROVIDER, _MODEL, "chat", price, actor_id=1, account_id=_ACCOUNT
        )
        await session.commit()
    return _MeteredProvider(evidence, engine)


async def _admit_first_and_tool(provider):
    initial = {
        "model": _MODEL,
        "stream": True,
        "store": False,
        "tools": [_TOOL_SPEC],
        "client_metadata": {
            "thread_id": _THREAD,
            "session_id": _THREAD,
            "turn_id": _TURN,
            "root_turn_id": _TURN,
        },
        "input": [{"type": "message", "role": "user", "content": _USER_PROMPT}],
    }
    await provider.exchange(initial)
    provider.observe_tool_call(
        thread=_THREAD,
        turn=_TURN,
        frame={
            "id": 12,
            "method": "item/tool/call",
            "params": {
                "threadId": _THREAD,
                "turnId": _TURN,
                "callId": _CALL_ID,
                "tool": _TOOL,
                "arguments": _ARGUMENTS,
            },
        },
    )
    provider.continuation.admit_reply(
        {
            "id": 12,
            "result": {
                "success": True,
                "contentItems": [{"type": "inputText", "text": _OUTPUT}],
            },
        }
    )
    second = deepcopy(initial)
    second["input"].extend(
        [
            _PROVIDER_CALL,
            {
                "type": "function_call_output",
                "id": _OUTPUT_ID,
                "call_id": _CALL_ID,
                "output": _OUTPUT,
            },
        ]
    )
    return second


def _assert_receipts(provider):
    attempts, usages, charges = provider.evidence()
    assert provider.sends == provider.terminal == [1, 2]
    assert len(attempts) == len(usages) == len(charges) == 2
    assert {row.call_id for row in attempts} == {_durable_id(1), _durable_id(2)}
    assert all(row.state == "usage_known" for row in attempts)
    usage_by_attempt = {row.actual_call_id: row for row in usages}
    assert [
        (
            usage_by_attempt[_durable_id(index)].input_tokens,
            usage_by_attempt[_durable_id(index)].output_tokens,
        )
        for index in (1, 2)
    ] == _USAGE


@pytest.mark.asyncio
async def test_exact_result_binds_distinct_durable_requests_and_blocks_replays(
    provider,
):
    second = await _admit_first_and_tool(provider)
    forged = deepcopy(second)
    forged["input"][-1]["output"] = "For a different fixture symbol"
    with pytest.raises(ContinuationRejected):
        await provider.exchange(forged)
    assert provider.sends == [1]
    assert len(provider.evidence()[0]) == 1
    await provider.exchange(second)
    _assert_receipts(provider)
    second["input"][-1]["id"] = "fco_11234567-abcd-7123-8123-123456abcdef"
    with pytest.raises(ContinuationRejected):
        provider.continuation.admit_request(second)
    for index in (1, 2):
        with pytest.raises(BillingError) as duplicate:
            await provider.responses(index)
        assert duplicate.value.code == "duplicate_actual_request"
    _assert_receipts(provider)


@pytest.mark.asyncio
async def test_revocation_after_tool_reply_prevents_second_admission(provider):
    second = await _admit_first_and_tool(provider)
    provider.live = False
    with pytest.raises(ReviewCancelledError):
        await provider.exchange(second)
    assert provider.sends == provider.terminal == [1]
    attempts, usages, charges = provider.evidence()
    assert len(attempts) == len(usages) == len(charges) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["cancelled", "disconnect", "usage_missing"])
async def test_second_send_cancel_or_unknown_uses_reconciliation(provider, failure):
    second = await _admit_first_and_tool(provider)
    reading = asyncio.Event()
    closed = asyncio.Event()

    async def lost_frames(index):
        try:
            for event in _response_events(index):
                if failure == "cancelled":
                    reading.set()
                    await asyncio.Future()
                if event["type"] == "response.completed":
                    if failure == "disconnect":
                        return
                    event["response"].pop("usage")
                yield event
        finally:
            closed.set()

    provider.frames = lost_frames
    if failure == "cancelled":
        sending = asyncio.create_task(provider.exchange(second))
        await asyncio.wait_for(reading.wait(), 1)
        provider.cancel.set()
        with pytest.raises(ReviewCancelledError):
            await asyncio.wait_for(sending, 1)
        provider.cancel.clear()
    else:
        with pytest.raises(CodexResponsesRejected):
            await provider.exchange(second)
    assert closed.is_set()
    assert provider.sends == [1, 2] and provider.terminal == [1]
    attempts, usages, charges = provider.evidence()
    assert {row.call_id: row.state for row in attempts} == {
        _durable_id(1): "usage_known",
        _durable_id(2): "pending_reconciliation",
    }
    assert len(charges) == 1
    usage = next(row for row in usages if row.actual_call_id == _durable_id(2))
    assert usage.usage_complete is False and usage.input_tokens is None
    assert (usage.outcome == "cancelled") == (failure == "cancelled")
    with pytest.raises(BillingError) as duplicate:
        await provider.responses(2)
    assert duplicate.value.code == "duplicate_actual_request"
    assert provider.sends == [1, 2]


@pytest.mark.asyncio
async def test_text_control_rejects_a_different_broker_slot_before_metering(evidence):
    candidate = _upstream_candidate()
    runner = SimpleNamespace(
        config=SimpleNamespace(expected_runner_image_digest="sha256:" + "a" * 64)
    )
    owner = SimpleNamespace(
        token="trusted", feature="agent", operation_id=_CONTEXT.operation_id
    )
    with bind_billing_context(_CONTEXT):
        control = CodexProviderControl(
            runner,
            task_id=_TASK,
            execution_round=_ROUND,
            owner=owner,
            candidate=candidate,
        )

        async def allowed():
            return True

        async def different_slot(*args, **kwargs):
            return {
                "state": "ready",
                "payload": {"model": candidate.model.model_id},
                "call_id": _CONTINUATION_CALL_ID,
                "next_sequence": 0,
            }

        control._live = allowed
        control._request = different_slot
        session = RegisteredCodexSession(_SESSION, control._fingerprint, "A" * 43)
        with pytest.raises(CodexResponsesRejected, match="does not match"):
            await control._relay_once(session, provider_client=None)
    assert evidence() == ([], [], [])


@pytest.mark.asyncio
async def test_pinned_codex_two_native_requests_have_distinct_metered_receipts(
    provider,
):
    await exercise_pinned_codex_dynamic_fixture(provider)
    _assert_receipts(provider)
