"""Review guidance is authorized per send and stays outside resumable history."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from backend.core.ai_protocol.errors import AIError, ContextOverflowError
from backend.core.ai_protocol.models import (
    AIErrorCategory,
    OptionalTransientModelContext,
    StopReason,
    UnifiedMessage,
    UnifiedRequest,
    UnifiedStreamEvent,
    UnifiedUsage,
)
from backend.services.activity_observability.observer import ObservedModelSender
from backend.services.ai_reviewer.unified_client import FallbackConfig, UnifiedAIClient
from tests.test_unified_client_compression import (
    _candidate,
    _install_stub,
    _RecordingAdapter,
    _RecordingObserver,
)

GUIDANCE = "private installed review fixture"


class _FirstFailure(_RecordingAdapter):
    def __init__(self, failure):
        super().__init__()
        self.failure = failure

    async def chat(self, client, endpoint, credential, request, *, timeout=None):
        if not self.requests:
            self.requests.append(request)
            raise AIError(self.failure, "fixture provider error")
        return await super().chat(
            client, endpoint, credential, request, timeout=timeout
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        AIErrorCategory.AUTH_INVALID,
        AIErrorCategory.RATE_LIMITED,
        AIErrorCategory.CONTEXT_OVERFLOW,
    ],
)
async def test_retry_fallback_and_compression_recovery_reload_guidance(
    monkeypatch, failure
):
    adapter = _FirstFailure(failure)
    _install_stub(monkeypatch, adapter)
    read = AsyncMock(side_effect=[GUIDANCE, None])
    canonical = [UnifiedMessage(role="user", content="review fixture")]
    compressor = (
        SimpleNamespace(
            enabled=True,
            maybe_compress=AsyncMock(return_value=(False, canonical)),
            compress_for_candidate=AsyncMock(return_value=canonical),
        )
        if failure == AIErrorCategory.CONTEXT_OVERFLOW
        else None
    )
    tools = [
        {
            "type": "function",
            "function": {"name": "read_file", "parameters": {"type": "object"}},
        }
    ]
    client = UnifiedAIClient(
        fallback_config=FallbackConfig(max_retries=1, initial_retry_delay=0),
        compressor=compressor,
    )
    try:
        response = await client.call_with_retry(
            [_candidate("primary"), _candidate("fallback")],
            canonical,
            model="",
            role="main",
            tools=tools,
            transient_context=read,
        )
    finally:
        await client.aclose()
    assert response.content == "ok"
    assert read.await_count == 2
    assert [item.content for item in adapter.requests[0].messages] == [
        "review fixture",
        GUIDANCE,
    ]
    assert adapter.requests[1].messages == canonical
    assert adapter.requests[0].tools == adapter.requests[1].tools
    assert [item.content for item in canonical] == ["review fixture"]
    if compressor is not None:
        assert (
            compressor.compress_for_candidate.await_args.kwargs["messages"] == canonical
        )
        assert response.meta.effective_messages == canonical


@pytest.mark.asyncio
async def test_context_budget_counts_transient_guidance_before_any_send(monkeypatch):
    adapter = _RecordingAdapter()
    _install_stub(monkeypatch, adapter)
    client = UnifiedAIClient(fallback_config=FallbackConfig(max_retries=0))
    try:
        with pytest.raises(ContextOverflowError):
            await client.call_with_retry(
                [_candidate("tiny", context_window_tokens=512)],
                [UnifiedMessage(role="user", content="review")],
                model="",
                role="main",
                transient_context=AsyncMock(return_value="text " * 1200),
            )
    finally:
        await client.aclose()
    assert adapter.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("over_budget", [False, True])
async def test_optional_reference_preserves_base_request_when_only_reference_exceeds_budget(
    monkeypatch, over_budget
):
    adapter = _RecordingAdapter()
    _install_stub(monkeypatch, adapter)
    canonical = [UnifiedMessage(role="user", content="current task")]
    load = AsyncMock(
        return_value="reference " * 1200 if over_budget else "Relevant reference only."
    )
    client = UnifiedAIClient(fallback_config=FallbackConfig(max_retries=0))
    try:
        response = await client.call_with_retry(
            [_candidate("tiny", context_window_tokens=512)],
            canonical,
            model="",
            role="main",
            transient_context=OptionalTransientModelContext(load),
        )
    finally:
        await client.aclose()
    assert response.content == "ok"
    load.assert_awaited_once()
    assert len(adapter.requests) == 1
    expected = (
        canonical
        if over_budget
        else [
            *canonical,
            UnifiedMessage(role="user", content="Relevant reference only."),
        ]
    )
    assert adapter.requests[0].messages == expected


@pytest.mark.asyncio
async def test_compression_and_observation_receive_only_canonical_messages(monkeypatch):
    adapter = _RecordingAdapter()
    _install_stub(monkeypatch, adapter)
    original = [UnifiedMessage(role="user", content="original input")]
    compressed = [UnifiedMessage(role="user", content="compressed input")]

    class Compressor:
        async def maybe_compress(self, _candidate, messages, **_kwargs):
            assert messages == original
            return True, compressed

    observed = []

    class Observer(_RecordingObserver):
        async def send_chat(
            self,
            adapter,
            client,
            candidate,
            request,
            *,
            provider_request=None,
            **kwargs,
        ):
            observed.append(request)
            return await super().send_chat(
                adapter, client, candidate, provider_request, **kwargs
            )

    observer = Observer()
    client = UnifiedAIClient(
        fallback_config=FallbackConfig(max_retries=0),
        compressor=Compressor(),
    )
    try:
        response = await client.call_with_retry(
            [_candidate("main", context_window_tokens=1024)],
            original,
            model="",
            role="main",
            observer=observer,
            transient_context=AsyncMock(return_value=GUIDANCE),
        )
    finally:
        await client.aclose()
    assert response.meta.effective_messages == compressed
    assert observer.replacements == [(compressed, "threshold")]
    assert observed[0].messages == compressed
    assert adapter.requests[0].messages == [
        *compressed,
        UnifiedMessage(role="user", content=GUIDANCE),
    ]
    assert adapter.requests[0].max_tokens < observed[0].max_tokens


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True])
async def test_real_observer_captures_canonical_payload_and_sends_wire_prompt(streamed):
    canonical = UnifiedRequest(
        "main", [UnifiedMessage(role="user", content="review")], 128
    )
    wire = replace(
        canonical,
        messages=[*canonical.messages, UnifiedMessage(role="user", content=GUIDANCE)],
    )

    class Adapter(_RecordingAdapter):
        @staticmethod
        def serialize_request(request):
            return {"messages": [message.content for message in request.messages]}

        async def stream(self, _client, _endpoint, _credential, request, **_kwargs):
            self.requests.append(request)
            yield UnifiedStreamEvent(
                type="done",
                usage=UnifiedUsage(input_tokens=8),
                stop_reason=StopReason.END_TURN,
            )

    adapter = Adapter()
    observer = ObservedModelSender(AsyncMock(), context=object())
    observer.begin = AsyncMock(return_value=None)
    observer._capture_projection = AsyncMock()
    observer._record_before_request_context = AsyncMock()
    args = (adapter, object(), _candidate("main"), canonical)
    kwargs = {"logical_call_id": "fixture", "provider_request": wire}
    if streamed:
        assert [
            event.type async for event in observer.send_stream(*args, **kwargs)
        ] == ["done"]
    else:
        result, _ = await observer.send_chat(*args, **kwargs)
        assert result.content == "ok"
    assert adapter.requests == [wire]
    assert (
        observer._record_before_request_context.await_args.kwargs["request"]
        is canonical
    )
    request_artifacts = [
        call.kwargs["payload"]
        for call in observer._capture_projection.await_args_list
        if call.kwargs["artifact_kind"] == "request_projection"
    ]
    assert request_artifacts == [{"messages": ["review"]}]
