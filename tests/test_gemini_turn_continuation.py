"""Gemini signatures travel only on the authenticated active-turn wire route."""

import asyncio
import json
from dataclasses import asdict, replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from backend.core.ai_protocol.adapters.gemini_native import GeminiNativeAdapter
from backend.core.ai_protocol.errors import AIError
from backend.core.ai_protocol.gemini_continuation import (
    bind_gemini_route,
    gemini_chat_turn,
    get_gemini_route,
)
from backend.core.ai_protocol.models import (
    ProtocolFamily,
    UnifiedMessage,
    UnifiedRequest,
    UnifiedToolCall,
)
from backend.core.ai_protocol.resolver import ResolvedChain
from backend.core.ai_protocol.stream_response import collect_stream_response
from backend.core.log_sanitizer import sanitize_exception_text
from backend.models.chat_models import ChatTurn
from backend.services import ai_usage_service, chat_service, chat_tools
from backend.services.ai_reviewer.api_client import AIApiClient
from backend.services.ai_reviewer.unified_client import FallbackConfig, UnifiedAIClient
from tests.test_chat_service import admit, create
from tests.test_chat_service import chat_db as chat_db_fixture
from tests.test_log_context import captured as captured_fixture
from tests.test_unified_client_fallback import _candidate

_SIGNATURE = "opaque-gemini-signed-fixture"
_PARTS = [
    {
        "functionCall": {
            "id": "native-a",
            "name": "lookup",
            "args": {"z": 3, "a": "a"},
        },
        "thoughtSignature": _SIGNATURE,
    },
    {"functionCall": {"id": "native-b", "name": "read", "args": {"number": 9}}},
]
chat_db = chat_db_fixture
captured = captured_fixture


@pytest.fixture(autouse=True)
def meter(monkeypatch):
    monkeypatch.setattr(ai_usage_service, "begin_ai_call", AsyncMock())
    monkeypatch.setattr(ai_usage_service, "finish_ai_call", AsyncMock())


def _sse(payload):
    return httpx.Response(
        200,
        text=f"data: {json.dumps(payload)}\n\n",
        headers={"content-type": "text/event-stream"},
    )


def _gemini_parts(parts):
    return _sse(
        {
            "candidates": [{"content": {"parts": parts}, "finishReason": "STOP"}],
            "usageMetadata": {"promptTokenCount": 9, "candidatesTokenCount": 2},
        }
    )


def _tool_history(response):
    return [
        UnifiedMessage("user", "find the value"),
        UnifiedMessage("assistant", tool_calls=response.tool_calls),
        *[
            UnifiedMessage("tool", '{"ok":true}', tool_call_id=call.id)
            for call in response.tool_calls
        ],
    ]


def _client(http):
    return UnifiedAIClient(
        http_client=http, fallback_config=FallbackConfig(max_retries=0)
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [True, False])
async def test_native_gemini_returns_exact_parts_only_in_active_wire_request(streaming):
    bodies = []

    def transport(request):
        bodies.append(json.loads(request.content))
        parts = _PARTS if len(bodies) == 1 else [{"text": "complete"}]
        if streaming:
            return _gemini_parts(parts)
        return httpx.Response(
            200,
            json={
                "candidates": [{"content": {"parts": parts}, "finishReason": "STOP"}]
            },
        )

    model = _candidate(
        ProtocolFamily.GEMINI_NATIVE, "gemini-fixture", account_id="account-a"
    )
    model = replace(
        model,
        model=replace(
            model.model,
            capabilities=replace(model.model.capabilities, streaming=streaming),
        ),
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as http:
        client = _client(http)
        with gemini_chat_turn():
            events = [
                event
                async for event in client.stream_with_retry(
                    [model], [UnifiedMessage("user", "find the value")]
                )
            ]
            response = await collect_stream_response(_events(events))
            history = _tool_history(response)
            assert [call.id for call in response.tool_calls] == ["native-a", "native-b"]
            assert _SIGNATURE not in json.dumps(
                [asdict(event) for event in events], default=str
            )
            assert _SIGNATURE not in json.dumps(
                [asdict(message) for message in history], default=str
            )
            replay = bind_gemini_route(
                UnifiedRequest(model.model.model_id, history, 100), model
            )
            assert _SIGNATURE not in json.dumps(
                GeminiNativeAdapter().serialize_request(replay)
            )
            answer = await collect_stream_response(
                client.stream_with_retry([model], history)
            )
            assert answer.content == "complete"
        with gemini_chat_turn():
            await collect_stream_response(client.stream_with_retry([model], history))

    assert bodies[1]["contents"][-2] == {"role": "model", "parts": _PARTS}
    assert bodies[1]["contents"][-1] == {
        "role": "user",
        "parts": [
            {
                "functionResponse": {
                    "id": "native-a",
                    "name": "lookup",
                    "response": {"ok": True},
                }
            },
            {
                "functionResponse": {
                    "id": "native-b",
                    "name": "read",
                    "response": {"ok": True},
                }
            },
        ],
    }
    assert _SIGNATURE not in json.dumps(bodies[2])


async def _events(events):
    for event in events:
        yield event


@pytest.mark.asyncio
@pytest.mark.parametrize("other_provider", [False, True])
async def test_gemini_fallback_never_forwards_another_routes_signature(other_provider):
    bodies = []

    def transport(request):
        bodies.append(json.loads(request.content))
        if len(bodies) == 1:
            return _gemini_parts(_PARTS)
        if len(bodies) == 2:
            return httpx.Response(
                503, json={"error": {"message": f"provider echo {_SIGNATURE}"}}
            )
        if not other_provider:
            return _gemini_parts([{"text": "fallback"}])
        return httpx.Response(
            200,
            text='data: {"choices":[{"delta":{"content":"fallback"}}]}\n\ndata: [DONE]\n\n',
            headers={"content-type": "text/event-stream"},
        )

    first = _candidate(
        ProtocolFamily.GEMINI_NATIVE, "gemini-fixture", account_id="account-a"
    )
    second = (
        _candidate(
            ProtocolFamily.OPENAI_COMPATIBLE,
            "compatible-fixture",
            account_id="account-b",
        )
        if other_provider
        else replace(first, account_id="account-b")
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as http:
        with gemini_chat_turn():
            client = _client(http)
            response = await collect_stream_response(
                client.stream_with_retry([first], [UnifiedMessage("user", "go")])
            )
            fallback = await collect_stream_response(
                client.stream_with_retry([first, second], _tool_history(response))
            )
    assert fallback.content == "fallback"
    assert len(bodies) == 3
    assert _SIGNATURE in json.dumps(bodies[1])
    assert _SIGNATURE not in json.dumps(bodies[2])


@pytest.mark.asyncio
async def test_gemini_cancellation_clears_scope_in_inherited_context():
    parent_ready, release_child = asyncio.Event(), asyncio.Event()
    model = _candidate(
        ProtocolFamily.GEMINI_NATIVE, "gemini-fixture", account_id="account-a"
    )
    call = UnifiedToolCall("native-a", "lookup", '{"z":3,"a":"a"}')
    children = []

    async def active_turn():
        with gemini_chat_turn():
            request = bind_gemini_route(
                UnifiedRequest(model.model.model_id, [], 100), model
            )
            route = get_gemini_route(request, model.endpoint, model.credential)
            assert route is not None
            route.remember(call, _PARTS[0])

            async def late_child():
                await release_child.wait()
                assert (
                    get_gemini_route(request, model.endpoint, model.credential) is None
                )
                route.remember(call, _PARTS[0])
                assert route.lookup(call) is None

            children.append(asyncio.create_task(late_child()))
            parent_ready.set()
            await asyncio.Future()

    parent = asyncio.create_task(active_turn())
    await asyncio.wait_for(parent_ready.wait(), 2)
    parent.cancel()
    with pytest.raises(asyncio.CancelledError):
        await parent
    release_child.set()
    await children[0]


@pytest.mark.asyncio
async def test_gemini_never_sends_altered_parts_and_redacts_provider_echoes(captured):
    model = _candidate(
        ProtocolFamily.GEMINI_NATIVE, "gemini-fixture", account_id="account-a"
    )
    adapter = GeminiNativeAdapter()
    call = UnifiedToolCall("native-a", "lookup", '{"z":3,"a":"a"}')
    original = UnifiedRequest(
        model.model.model_id, [UnifiedMessage("assistant", tool_calls=[call])], 100
    )
    observed = []

    def transport(request):
        observed.append(request.content.decode())
        message = (
            f"echo {_SIGNATURE}" if _SIGNATURE in observed[-1] else "fixture rejected"
        )
        return httpx.Response(400, json={"error": {"message": message}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as http:
        with gemini_chat_turn():
            bound = bind_gemini_route(original, model)
            route = get_gemini_route(bound, model.endpoint, model.credential)
            assert route is not None
            route.remember(call, _PARTS[0])
            invalid_call = replace(call, arguments='{"z":4,"a":"a"}')
            modified = replace(
                bound, messages=[UnifiedMessage("assistant", tool_calls=[invalid_call])]
            )
            with pytest.raises(AIError):
                await adapter.chat(http, model.endpoint, model.credential, modified)
            with pytest.raises(AIError):
                await adapter.chat(http, model.endpoint, "different-credential", bound)
            with pytest.raises(AIError) as failure:
                await adapter.chat(http, model.endpoint, model.credential, bound)
        assert _SIGNATURE not in sanitize_exception_text(failure.value)
    assert _SIGNATURE not in observed[0] and _SIGNATURE not in observed[1]
    assert _SIGNATURE in observed[2]
    assert captured and _SIGNATURE not in json.dumps(captured, default=str)


@pytest.mark.asyncio
async def test_chat_turn_keeps_gemini_signature_in_wire_and_out_of_persisted_history(
    chat_db,
    monkeypatch,
):
    if not chat_service.get_platform_runtime().available():
        pytest.skip("Pinned Pi runtime is unavailable in this source checkout")
    bodies = []
    part = {
        "functionCall": {
            "id": "call-native-issue",
            "name": "github_issue",
            "args": {"number": 9},
        },
        "thoughtSignature": _SIGNATURE,
    }

    def transport(request):
        bodies.append(json.loads(request.content))
        return _gemini_parts(
            [part] if len(bodies) == 1 else [{"text": "Issue checked"}]
        )

    model = _candidate(
        ProtocolFamily.GEMINI_NATIVE, "gemini-fixture", account_id="account-a"
    )
    chain = ResolvedChain("main", [model])
    monkeypatch.setattr(
        chat_service, "resolve_role_from_config", AsyncMock(return_value=chain)
    )
    monkeypatch.setattr(
        AIApiClient, "_resolve_role_chain", AsyncMock(return_value=chain)
    )
    monkeypatch.setattr(chat_service, "finish_billing_operation", AsyncMock())
    repo = SimpleNamespace(id=23, full_name="owner/project")
    monkeypatch.setattr(chat_tools, "open_repository", AsyncMock(return_value=repo))
    monkeypatch.setattr(
        chat_tools,
        "read_github_tool",
        AsyncMock(return_value={"title": "Fixture issue"}),
    )

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as http:
        client = _client(http)
        monkeypatch.setattr(AIApiClient, "_get_unified_client", lambda _self: client)
        conversation = await create(chat_db, repo=True)
        admission = await admit(chat_db, conversation, "Read the issue")
        events = [event async for event in chat_service.stream_turn(admission)]

    assert len(bodies) == 2
    assert bodies[1]["contents"][-2] == {"role": "model", "parts": [part]}
    assert bodies[1]["contents"][-1]["parts"] == [
        {
            "functionResponse": {
                "id": "call-native-issue",
                "name": "github_issue",
                "response": {"title": "Fixture issue"},
            }
        },
    ]
    assert _SIGNATURE not in json.dumps(events)
    assert any(
        event.get("type") == "tool" and event.get("status") == "completed"
        for event in events
    )
    async with chat_db() as db:
        row = await db.get(ChatTurn, admission.id)
        persisted = {
            field.name: getattr(row, field.name) for field in ChatTurn.__table__.columns
        }
        assert row.status == "completed" and row.answer == "Issue checked"
        assert _SIGNATURE not in json.dumps(persisted, default=str)
