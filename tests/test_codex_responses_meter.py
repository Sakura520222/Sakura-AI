"""No provider or Codex process is started. Billing writes use isolated SQLite."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from time import monotonic

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.core.ai_protocol.errors import ReviewCancelledError
from backend.models.ai_usage_models import AIUsageRecord
from backend.models.billing_models import BillingCallAttempt, BillingUsageCharge
from backend.services.billing_context import (
    BillingContext,
    bind_billing_context,
    get_pending_billing_failure,
)
from backend.services.billing_service import BillingError, BillingService
from backend.services.codex_responses_meter import (
    CodexResponsesCall,
    CodexResponsesIdentity,
    CodexResponsesRejected,
)
from tests.test_billing_usage_attribution import fund_and_price
from tests.test_billing_usage_attribution import sql_runtime as runtime_fixture

sql_runtime = runtime_fixture
_SCOPE = CodexResponsesIdentity(17, "managed-session", "provider-request", "test-model")
_CONTEXT = BillingContext(1, "codex-fixture-operation", "agent", {"agent_task_id": 17})
_USAGE = {
    "input_tokens": 1000,
    "input_tokens_details": {"cached_tokens": 200},
    "output_tokens": 30,
    "output_tokens_details": {"reasoning_tokens": 0},
    "total_tokens": 1030,
}


def _created():
    return {
        "type": "response.created",
        "response": {
            "id": "resp-fixture",
            "model": _SCOPE.model_id,
            "status": "in_progress",
        },
    }


def _completed(
    usage, *, model=_SCOPE.model_id, response_id="resp-fixture", status="completed"
):
    return {
        "type": "response.completed",
        "response": {
            "id": response_id,
            "model": model,
            "status": status,
            "usage": usage,
        },
    }


@pytest.fixture
def evidence(sql_runtime):
    _, engine, _ = sql_runtime

    def inspect():
        with Session(engine) as session:
            return (
                session.scalars(select(BillingCallAttempt)).all(),
                session.scalars(select(AIUsageRecord)).all(),
                session.scalars(select(BillingUsageCharge)).all(),
            )

    return inspect


async def _price(sql_runtime):
    factory, _, _ = sql_runtime
    configuration = await fund_and_price(
        factory, provider="provider", model=_SCOPE.model_id
    )
    async with factory() as db:
        current = await BillingService(db).publish_price(
            "provider",
            _SCOPE.model_id,
            "chat",
            configuration,
            actor_id=1,
            account_id="codex-test-account",
        )
        await db.commit()
        return current.id, dict(current.config)


class Harness:
    def __init__(self, *, idle=1.0):
        self.allowed = True
        self.signal = asyncio.Event()
        self.emitted = []
        self.sent = 0
        self.timeout = idle

    async def check_live(self):
        return self.allowed

    async def emit(self, event):
        self.emitted.append(event)

    def call(self):
        return CodexResponsesCall(
            _SCOPE,
            billing=_CONTEXT,
            provider_id="provider",
            account_id="codex-test-account",
            check_live=self.check_live,
            cancel_event=self.signal,
            read_timeout=self.timeout,
        )

    async def frames(self, *, usage=_USAGE, model=_SCOPE.model_id):
        self.sent += 1
        yield _created()
        yield {
            "type": "response.output_text.delta",
            "delta": "hello",
            "usage": {"input_tokens": 500000},
        }
        yield _completed(usage, model=model)


@pytest.mark.asyncio
async def test_durable_attempt_exists_before_send_and_replay_cannot_send_again(
    sql_runtime, evidence
):
    await _price(sql_runtime)
    fixture = Harness()
    first = fixture.call()
    rehydrated = fixture.call()

    async def begin_frames():
        attempts, usages, charges = evidence()
        assert len(attempts) == 1 and attempts[0].state == "started"
        assert not usages and not charges
        async for frame in fixture.frames():
            yield frame

    async def emitted(event):
        if event["type"] == "response.completed":
            attempts, _, _ = evidence()
            assert attempts[0].state == "usage_known"
        await fixture.emit(event)

    with bind_billing_context(_CONTEXT):
        await first.run(_SCOPE, open_frames=begin_frames, emit=emitted)
        with pytest.raises(CodexResponsesRejected, match="already used"):
            await first.run(_SCOPE, open_frames=fixture.frames, emit=emitted)
        with pytest.raises(BillingError) as duplicate:
            await rehydrated.run(_SCOPE, open_frames=fixture.frames, emit=emitted)
        assert duplicate.value.code == "duplicate_actual_request"
        assert get_pending_billing_failure() is None
    attempts, usages, charges = evidence()
    assert fixture.sent == len(attempts) == len(charges) == 1
    assert fixture.emitted[-1]["type"] == "response.completed"
    assert attempts[0].account_id == "codex-test-account"
    assert attempts[0].operation_id == _CONTEXT.operation_id
    assert attempts[0].model_id == _SCOPE.model_id
    assert attempts[0].protocol_family == "openai_responses"
    assert usages[0].input_tokens == 1000
    assert usages[0].output_tokens == 30
    assert usages[0].cached_input_tokens == 200
    assert usages[0].reasoning_tokens == 0


@pytest.mark.asyncio
async def test_scoped_codex_call_keeps_its_price_if_the_single_current_row_changes(
    sql_runtime, evidence
):
    factory, _, _ = sql_runtime
    price_id, configuration = await _price(sql_runtime)
    fixture = Harness()

    async def reprice_after_admission():
        attempt = evidence()[0][0]
        assert attempt.price_profile_id == price_id
        assert attempt.price_snapshot == configuration
        async with factory() as db:
            current = await BillingService(db).publish_price(
                "provider",
                _SCOPE.model_id,
                "chat",
                {**configuration, "input_price": "25"},
                actor_id=1,
                account_id="codex-test-account",
                expected_price_id=price_id,
            )
            await db.commit()
            assert current.id == price_id and current.config["input_price"] == "25"
        async for frame in fixture.frames():
            yield frame

    with bind_billing_context(_CONTEXT):
        await fixture.call().run(
            _SCOPE, open_frames=reprice_after_admission, emit=fixture.emit
        )
    attempts, usages, charges = evidence()
    assert len(attempts) == len(usages) == len(charges) == 1
    assert attempts[0].price_snapshot == configuration
    assert charges[0].price_profile_id == price_id
    assert charges[0].snapshot["input_price"] == configuration["input_price"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "usage", [None, {"input_tokens": 1}, {"input_tokens": 2, "output_tokens": False}]
)
async def test_missing_or_incomplete_actual_usage_can_only_be_reconciled(
    sql_runtime, evidence, usage
):
    await _price(sql_runtime)
    fixture = Harness()
    with bind_billing_context(_CONTEXT):
        await fixture.call().run(
            _SCOPE, open_frames=lambda: fixture.frames(usage=usage), emit=fixture.emit
        )
    attempts, usages, charges = evidence()
    assert attempts[0].state == "pending_reconciliation"
    assert usages[0].output_tokens is None and usages[0].usage_complete is False
    assert not charges


@pytest.mark.asyncio
async def test_scope_and_usage_route_are_fenced_before_and_during_stream(
    sql_runtime, evidence
):
    await _price(sql_runtime)
    fixture = Harness()
    call = fixture.call()
    with pytest.raises(CodexResponsesRejected, match="scope"):
        await call.run(_SCOPE, open_frames=fixture.frames, emit=fixture.emit)
    with bind_billing_context(_CONTEXT):
        for other in (
            replace(_SCOPE, task_id=18),
            replace(_SCOPE, session_id="different-session"),
            replace(_SCOPE, request_id="different-request"),
            replace(_SCOPE, model_id="different-model"),
        ):
            with pytest.raises(CodexResponsesRejected, match="scope"):
                await call.run(other, open_frames=fixture.frames, emit=fixture.emit)
        fixture.allowed = False
        with pytest.raises(ReviewCancelledError):
            await call.run(_SCOPE, open_frames=fixture.frames, emit=fixture.emit)
    assert fixture.sent == 0 and evidence() == ([], [], [])

    fixture.allowed = True
    with bind_billing_context(_CONTEXT):
        with pytest.raises(CodexResponsesRejected, match="provider model"):
            await fixture.call().run(
                _SCOPE,
                open_frames=lambda: fixture.frames(model="wrong-route"),
                emit=fixture.emit,
            )
    attempts, usages, charges = evidence()
    assert attempts[0].state == "pending_reconciliation"
    assert usages[0].input_tokens is None
    assert not charges


@pytest.mark.asyncio
async def test_cancel_interrupts_blocked_read_closes_stream_and_blocks_subsequent_emit(
    sql_runtime, evidence
):
    await _price(sql_runtime)
    fixture = Harness()
    reading = asyncio.Event()
    closed = asyncio.Event()
    never = asyncio.Event()

    async def blocked_frames():
        fixture.sent += 1
        try:
            reading.set()
            await never.wait()
            yield {"type": "response.output_text.delta"}
        finally:
            closed.set()

    with bind_billing_context(_CONTEXT):
        runner = asyncio.create_task(
            fixture.call().run(_SCOPE, open_frames=blocked_frames, emit=fixture.emit)
        )
        await asyncio.wait_for(reading.wait(), 1)
        fixture.signal.set()
        with pytest.raises(ReviewCancelledError):
            await asyncio.wait_for(runner, 1)
        with pytest.raises(ReviewCancelledError):
            await fixture.call().run(
                _SCOPE, open_frames=fixture.frames, emit=fixture.emit
            )
    attempts, usages, charges = evidence()
    assert closed.is_set() and not fixture.emitted and fixture.sent == 1
    assert attempts[0].state == "pending_reconciliation"
    assert usages[0].outcome == "cancelled" and not charges


@pytest.mark.asyncio
@pytest.mark.parametrize("stall", [False, True])
async def test_reads_use_idle_timeout_instead_of_total_elapsed_budget(
    sql_runtime, evidence, stall
):
    await _price(sql_runtime)
    fixture = Harness(idle=0.1)

    async def frames():
        if stall:
            await asyncio.sleep(1)
        yield _created()
        for _ in range(4):
            await asyncio.sleep(0.04)
            yield {"type": "response.output_text.delta", "delta": "."}
        yield _completed(_USAGE)

    with bind_billing_context(_CONTEXT):
        if stall:
            with pytest.raises(TimeoutError):
                await fixture.call().run(_SCOPE, open_frames=frames, emit=fixture.emit)
        else:
            await fixture.call().run(_SCOPE, open_frames=frames, emit=fixture.emit)
    attempts, _, _ = evidence()
    assert attempts[0].state == ("pending_reconciliation" if stall else "usage_known")
    assert len(fixture.emitted) == (0 if stall else 6)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "terminal",
    [
        _completed(_USAGE, response_id="another-response"),
        _completed(_USAGE, status="failed"),
        {"type": "thread/tokenUsage/updated", "params": {"total": _USAGE}},
    ],
)
async def test_stream_rejects_wrong_provider_identity_status_and_cli_usage(
    sql_runtime, evidence, terminal
):
    await _price(sql_runtime)
    fixture = Harness()

    async def frames():
        yield _created()
        yield terminal

    with bind_billing_context(_CONTEXT), pytest.raises(CodexResponsesRejected):
        await fixture.call().run(_SCOPE, open_frames=frames, emit=fixture.emit)
    attempts, usages, charges = evidence()
    assert attempts[0].state == "pending_reconciliation"
    assert not charges and not usages[0].usage_reported
    assert fixture.emitted == [_created()]


@pytest.mark.asyncio
async def test_revocation_during_stream_drops_next_event(sql_runtime, evidence):
    await _price(sql_runtime)
    fixture = Harness()

    async def frames():
        yield _created()
        fixture.allowed = False
        yield {"type": "response.output_text.delta", "delta": "unpublished"}
        pytest.fail("Revoked stream must be closed before another read")

    with bind_billing_context(_CONTEXT), pytest.raises(ReviewCancelledError):
        await fixture.call().run(_SCOPE, open_frames=frames, emit=fixture.emit)
    attempts, usages, charges = evidence()
    assert fixture.emitted == [_created()]
    assert attempts[0].state == "pending_reconciliation"
    assert usages[0].outcome == "cancelled" and not charges


@pytest.mark.asyncio
async def test_unconfirmed_ledger_write_blocks_completed_delivery(
    sql_runtime, evidence, monkeypatch
):
    await _price(sql_runtime)
    fixture = Harness()

    async def unavailable_write(**kwargs):
        return False

    monkeypatch.setattr(
        "backend.services.ai_usage_service.finish_ai_call", unavailable_write
    )
    with (
        bind_billing_context(_CONTEXT),
        pytest.raises(RuntimeError, match="requires a durable result"),
    ):
        await fixture.call().run(_SCOPE, open_frames=fixture.frames, emit=fixture.emit)
    attempts, usages, charges = evidence()
    assert attempts[0].state == "started" and not usages and not charges
    assert not any(event["type"] == "response.completed" for event in fixture.emitted)


@pytest.mark.asyncio
async def test_persisted_receipt_also_fences_replay_while_owner_is_streaming(
    sql_runtime, evidence
):
    await _price(sql_runtime)
    fixture = Harness()
    reading = asyncio.Event()
    release = asyncio.Event()

    async def frames():
        reading.set()
        await release.wait()
        async for frame in fixture.frames():
            yield frame

    with bind_billing_context(_CONTEXT):
        running = asyncio.create_task(
            fixture.call().run(_SCOPE, open_frames=frames, emit=fixture.emit)
        )
        try:
            await asyncio.wait_for(reading.wait(), 1)
            with pytest.raises(BillingError) as duplicate:
                await fixture.call().run(
                    _SCOPE, open_frames=fixture.frames, emit=fixture.emit
                )
            assert duplicate.value.code == "duplicate_actual_request"
            assert evidence()[0][0].state == "started" and fixture.sent == 0
        finally:
            release.set()
            await running
    attempts, usages, charges = evidence()
    assert fixture.sent == len(attempts) == len(usages) == len(charges) == 1


def _upstream_candidate():
    from backend.core.ai_protocol.models import ProtocolFamily
    from tests.test_unified_client_fallback import _candidate

    candidate = _candidate(
        ProtocolFamily.OPENAI_RESPONSES,
        _SCOPE.model_id,
        account_id="codex-test-account",
    )
    return replace(
        candidate,
        provider=replace(candidate.provider, id="provider"),
        endpoint=replace(candidate.endpoint, chat_path="responses"),
    )


def _sse(event):
    return ("data: " + json.dumps(event) + "\r\n\r\n").encode()


class _SlowFrames(httpx.AsyncByteStream):
    async def __aiter__(self):
        beginning = _sse(_created())
        for start in range(0, len(beginning), 10):
            await asyncio.sleep(0.02)
            yield beginning[start : start + 10]
        yield b": a heartbeat\n\n"
        yield _sse({"type": "response.output_text.delta", "delta": "fixture"})
        yield _sse(_completed(_USAGE))


@pytest.mark.asyncio
async def test_authorized_provider_relay_preserves_events_and_partial_read_progress(
    sql_runtime,
    evidence,
):
    await _price(sql_runtime)
    fixture = Harness(idle=0.15)
    candidate = _upstream_candidate()

    reads = []

    async def progressed():
        reads.append(True)

    def http(request):
        assert str(request.url) == candidate.endpoint.base_url + "responses"
        assert request.headers["Authorization"] == "Bearer key"
        assert request.extensions["timeout"]["read"] == fixture.timeout
        assert json.loads(request.content) == {
            "model": _SCOPE.model_id,
            "input": "hello",
            "stream": True,
            "store": False,
        }
        assert evidence()[0][0].state == "started"
        return httpx.Response(
            200,
            stream=_SlowFrames(),
            headers={"Content-Type": "text/event-stream"},
        )

    with bind_billing_context(_CONTEXT):
        async with httpx.AsyncClient(transport=httpx.MockTransport(http)) as client:
            began = monotonic()
            await fixture.call().run_provider(
                _SCOPE,
                candidate=candidate,
                client=client,
                payload={"model": _SCOPE.model_id, "input": "hello"},
                emit=fixture.emit,
                emit_read_progress=progressed,
            )
            assert monotonic() - began > fixture.timeout
    assert len(reads) > len(fixture.emitted)
    assert [item["type"] for item in fixture.emitted] == [
        "response.created",
        "response.output_text.delta",
        "response.completed",
    ]
    assert len(evidence()[2]) == 1


@pytest.mark.parametrize(
    "untrusted",
    [
        {"model": "other"},
        {"tools": [{"type": "web_search"}]},
        {"previous_response_id": "another-session"},
        {"store": True},
        {
            "input": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "input_image",
                            "image_url": "http://127.0.0.1/private",
                        },
                    ],
                }
            ]
        },
        {"input": [{"role": ["user"], "content": "hello"}]},
        {"input": "x" * (1024 * 1024)},
    ],
)
@pytest.mark.asyncio
async def test_provider_relay_refuses_unscoped_requests_before_ledger_admission(
    untrusted,
    sql_runtime,
    evidence,
):
    fixture = Harness()

    def http(_):
        raise AssertionError("No provider call is authorized")

    with bind_billing_context(_CONTEXT):
        async with httpx.AsyncClient(transport=httpx.MockTransport(http)) as client:
            with pytest.raises(CodexResponsesRejected):
                await fixture.call().run_provider(
                    _SCOPE,
                    candidate=_upstream_candidate(),
                    client=client,
                    payload={"model": _SCOPE.model_id, "input": "hello", **untrusted},
                    emit=fixture.emit,
                )
    assert not any(evidence())


@pytest.mark.asyncio
async def test_provider_relay_never_follows_upstream_redirect(sql_runtime, evidence):
    await _price(sql_runtime)
    fixture = Harness()
    received = []

    def http(request):
        received.append(str(request.url))
        return httpx.Response(
            307, headers={"Location": "https://outside.example/responses"}
        )

    with bind_billing_context(_CONTEXT):
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(http), follow_redirects=True
        ) as client:
            with pytest.raises(CodexResponsesRejected, match="HTTP 307"):
                await fixture.call().run_provider(
                    _SCOPE,
                    candidate=_upstream_candidate(),
                    client=client,
                    payload={"model": _SCOPE.model_id, "input": "hello"},
                    emit=fixture.emit,
                )
    assert len(received) == 1 and not fixture.emitted
    assert not evidence()[2]


@pytest.mark.parametrize(
    "tool_event",
    [
        {"type": "response.output_item.added", "item": {"type": "function_call"}},
        {"type": "response.function_call_arguments.delta", "delta": "fixture"},
        {
            "type": "response.output_item.done",
            "item": {
                "type": "message",
                "role": "assistant",
                "content": [
                    {
                        "type": "output_text",
                        "text": "fixture",
                        "annotations": [
                            {"type": "file_citation", "file_id": "fixture-attachment"}
                        ],
                    }
                ],
            },
        },
        {
            "type": "response.content_part.added",
            "part": {"type": "output_image", "file_id": "fixture-attachment"},
        },
        {
            **_completed(_USAGE),
            "response": {
                **_completed(_USAGE)["response"],
                "output": [{"type": "computer_call"}],
            },
        },
    ],
)
@pytest.mark.asyncio
async def test_provider_relay_does_not_forward_tool_events_in_text_lane(
    sql_runtime,
    evidence,
    tool_event,
):
    class Source(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield _sse(_created()) + _sse(tool_event)

    fixture = Harness()
    await _price(sql_runtime)
    transport = httpx.MockTransport(
        lambda _: httpx.Response(
            200,
            stream=Source(),
            headers={"Content-Type": "text/event-stream"},
        )
    )
    with bind_billing_context(_CONTEXT):
        async with httpx.AsyncClient(transport=transport) as client:
            with pytest.raises(CodexResponsesRejected, match="text lane rejected"):
                await fixture.call().run_provider(
                    _SCOPE,
                    candidate=_upstream_candidate(),
                    client=client,
                    payload={"model": _SCOPE.model_id, "input": "hello"},
                    emit=fixture.emit,
                )
    assert [item["type"] for item in fixture.emitted] == ["response.created"]
    assert not evidence()[2]


@pytest.mark.parametrize(
    "response_id,accepted",
    [
        ("provider:opaque+/identifier=", True),
        ("bad\nidentity", False),
    ],
)
@pytest.mark.asyncio
async def test_provider_response_identifiers_are_opaque_bounded_values(
    sql_runtime,
    evidence,
    response_id,
    accepted,
):
    fixture = Harness()
    await _price(sql_runtime)

    async def frames():
        start = _created()
        start["response"]["id"] = response_id
        yield start
        yield _completed(_USAGE, response_id=response_id)

    with bind_billing_context(_CONTEXT):
        task = fixture.call()
        if accepted:
            await task.run(_SCOPE, open_frames=frames, emit=fixture.emit)
        else:
            with pytest.raises(CodexResponsesRejected, match="provider identity"):
                await task.run(_SCOPE, open_frames=frames, emit=fixture.emit)
    assert bool(evidence()[2]) == accepted
