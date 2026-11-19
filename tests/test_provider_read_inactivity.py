"""A real HTTP reader times out on inactivity rather than elapsed time."""

import asyncio
import json
from contextlib import asynccontextmanager, suppress
from dataclasses import replace
from unittest.mock import AsyncMock

import httpx
import pytest

from backend.core.ai_protocol.errors import AIError, AllCandidatesFailedError
from backend.core.ai_protocol.models import StopReason, UnifiedMessage, UnifiedRequest
from backend.core.ai_protocol.registry import get_adapter
from backend.core.ai_protocol.resolver import resolve_candidate
from backend.core.ai_protocol.stream_response import complete_provider_response
from backend.services import ai_usage_service
from backend.services.ai_reviewer.unified_client import FallbackConfig, UnifiedAIClient


@asynccontextmanager
async def provider_socket(respond):
    requests = []
    handlers = set()

    async def handle(reader, writer):
        task = asyncio.current_task()
        handlers.add(task)
        try:
            header_bytes = await reader.readuntil(b"\r\n\r\n")
            headers = dict(
                line.split(b":", 1)
                for line in header_bytes.lower().split(b"\r\n")[1:]
                if b":" in line
            )
            payload = await reader.readexactly(int(headers[b"content-length"]))
            requests.append(json.loads(payload))
            await respond(writer)
        except ConnectionError, asyncio.IncompleteReadError:
            pass
        finally:
            writer.close()
            with suppress(ConnectionError):
                await writer.wait_closed()
            handlers.discard(task)

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    try:
        yield f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1", requests
    finally:
        server.close()
        await server.wait_closed()
        active = list(handlers)
        for task in active:
            task.cancel()
        await asyncio.gather(*active, return_exceptions=True)


async def send_bytes(writer, data):
    writer.write(data)
    await writer.drain()


def event(payload):
    return ("data: " + json.dumps(payload) + "\n\n").encode()


async def start_sse(writer):
    await send_bytes(
        writer,
        b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n",
    )


@pytest.fixture
def observed_usage(monkeypatch):
    finish = AsyncMock()
    monkeypatch.setattr(ai_usage_service, "begin_ai_call", AsyncMock())
    monkeypatch.setattr(ai_usage_service, "finish_ai_call", finish)
    monkeypatch.setattr(ai_usage_service, "finish_billing_operation", AsyncMock())
    return finish


@pytest.mark.asyncio
async def test_active_stream_outlasts_idle_window_and_preserves_parallel_tool_arguments(
    observed_usage,
):
    async def respond(writer):
        await start_sse(writer)
        for _ in range(8):
            await asyncio.sleep(0.06)
            await send_bytes(writer, b": heartbeat\n\n")
        await send_bytes(
            writer,
            event(
                {
                    "choices": [
                        {
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "id": "call-a",
                                        "function": {
                                            "name": "first",
                                            "arguments": '{"n":',
                                        },
                                    },
                                    {
                                        "index": 1,
                                        "id": "call-b",
                                        "function": {
                                            "name": "second",
                                            "arguments": '{"text":"',
                                        },
                                    },
                                ]
                            }
                        }
                    ]
                }
            ),
        )
        await send_bytes(
            writer,
            event(
                {
                    "choices": [
                        {
                            "delta": {
                                "tool_calls": [
                                    {"index": 1, "function": {"arguments": '汉字"}'}},
                                    {"index": 0, "function": {"arguments": "2}"}},
                                ]
                            },
                            "finish_reason": "tool_calls",
                        }
                    ]
                }
            ),
        )
        await send_bytes(
            writer,
            event(
                {"choices": [], "usage": {"prompt_tokens": 7, "completion_tokens": 5}}
            )
            + b"data: [DONE]\n\n",
        )

    async with (
        provider_socket(respond) as (base, requests),
        httpx.AsyncClient(trust_env=False) as http,
    ):
        model = resolve_candidate("custom", "stream-fixture", "fixture", base)
        client = UnifiedAIClient(
            http_client=http,
            fallback_config=FallbackConfig(inactivity_timeout=0.25, max_retries=0),
        )
        async with asyncio.timeout(4):
            response = await client.call_with_retry(
                [model], [UnifiedMessage("user", "hi")], model="stream-fixture"
            )
        assert requests[0]["stream"] is True
        assert requests[0]["stream_options"] == {"include_usage": True}
        assert response.stop_reason is StopReason.TOOL_USE
        assert [
            (call.id, call.name, call.arguments) for call in response.tool_calls
        ] == [
            ("call-a", "first", '{"n":2}'),
            ("call-b", "second", '{"text":"汉字"}'),
        ]
        assert response.usage.input_tokens == 7 and response.usage.output_tokens == 5
        assert observed_usage.await_args.kwargs["call_kind"] == "chat_stream"


@pytest.mark.asyncio
@pytest.mark.parametrize("public_stream", [False, True])
async def test_idle_after_output_keeps_partial_usage_and_does_not_replay(
    public_stream, observed_usage
):
    async def respond(writer):
        await start_sse(writer)
        await send_bytes(
            writer,
            event(
                {
                    "choices": [{"delta": {"content": "partial"}}],
                    "usage": {"prompt_tokens": 11},
                }
            ),
        )
        await asyncio.sleep(1)

    async with (
        provider_socket(respond) as (base, requests),
        httpx.AsyncClient(trust_env=False) as http,
    ):
        primary = resolve_candidate("custom", "primary", "fixture", base)
        fallback = resolve_candidate("custom", "fallback", "fixture", base)
        client = UnifiedAIClient(
            http_client=http,
            fallback_config=FallbackConfig(
                inactivity_timeout=0.1, max_retries=1, initial_retry_delay=0
            ),
        )
        messages = [UnifiedMessage("user", "hi")]
        emitted = []
        async with asyncio.timeout(4):
            with pytest.raises(AIError) as failure:
                if public_stream:
                    async for item in client.stream_with_retry(
                        [primary, fallback], messages
                    ):
                        emitted.append(item)
                else:
                    await client.call_with_retry(
                        [primary, fallback], messages, model="primary"
                    )
        assert isinstance(failure.value.__cause__, httpx.ReadTimeout)
        assert len(requests) == 1
        if public_stream:
            assert [item.text for item in emitted if item.type == "text_delta"] == [
                "partial"
            ]
        else:
            assert failure.value.output_started is True
        persisted = observed_usage.await_args.kwargs
        assert persisted["outcome"] == "failed" and persisted["usage_complete"] is False
        assert persisted["usage"].input_tokens == 11


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("request_usage", "final_usage", "sentinel"),
    [
        (True, False, False),
        (True, True, False),
        (False, False, False),
        (True, False, True),
    ],
)
async def test_compatible_choice_finish_waits_for_requested_usage(
    request_usage, final_usage, sentinel, observed_usage
):
    async def respond(writer):
        await start_sse(writer)
        await send_bytes(writer, event({"choices": [{"delta": {"content": "answer"}}]}))
        if not sentinel:
            await send_bytes(
                writer, event({"choices": [], "usage": {"prompt_tokens": 11}})
            )
        await send_bytes(
            writer, event({"choices": [{"delta": {}, "finish_reason": "stop"}]})
        )
        if final_usage:
            await send_bytes(
                writer,
                event(
                    {
                        "choices": [],
                        "usage": {"prompt_tokens": 11, "completion_tokens": 5},
                    }
                ),
            )
        if sentinel:
            await send_bytes(writer, b"data: [DONE]\n\n")

    async with (
        provider_socket(respond) as (base, requests),
        httpx.AsyncClient(trust_env=False) as http,
    ):
        primary = resolve_candidate("custom", "primary", "fixture", base)
        fallback = resolve_candidate("custom", "fallback", "fixture", base)
        capabilities = replace(primary.model.capabilities, stream_usage=request_usage)
        primary = replace(
            primary, model=replace(primary.model, capabilities=capabilities)
        )
        client = UnifiedAIClient(
            http_client=http, fallback_config=FallbackConfig(max_retries=1)
        )
        chunks = []

        async def collect():
            async for chunk in client.stream_with_retry(
                [primary, fallback], [UnifiedMessage("user", "hi")]
            ):
                chunks.append(chunk)

        if request_usage and not final_usage and not sentinel:
            with pytest.raises(AIError, match="before completion"):
                await collect()
            assert [chunk.type for chunk in chunks] == ["text_delta", "usage"]
            persisted = observed_usage.await_args.kwargs
            assert persisted["outcome"] == "failed" and not persisted["usage_complete"]
            assert persisted["usage"].input_tokens == 11
            assert "output_tokens" not in persisted["usage"].reported_fields
        else:
            await collect()
            assert [chunk.type for chunk in chunks].count("done") == 1
            assert (
                chunks[-1].type == "done"
                and chunks[-1].stop_reason is StopReason.END_TURN
            )
            if final_usage:
                assert chunks[-2].usage.output_tokens == 5
            if sentinel:
                usage = observed_usage.await_args.kwargs["usage"]
                assert not getattr(usage, "reported_fields", None)
        assert len(requests) == 1
        assert ("stream_options" in requests[0]) is request_usage


@pytest.mark.asyncio
async def test_final_candidate_failure_retains_read_timeout_cause(observed_usage):
    async def respond(writer):
        await asyncio.sleep(1)

    async with (
        provider_socket(respond) as (base, requests),
        httpx.AsyncClient(trust_env=False) as http,
    ):
        model = resolve_candidate("custom", "stream-fixture", "fixture", base)
        client = UnifiedAIClient(
            http_client=http,
            fallback_config=FallbackConfig(inactivity_timeout=0.08, max_retries=0),
        )
        with pytest.raises(AllCandidatesFailedError) as failure:
            await client.call_with_retry(
                [model], [UnifiedMessage("user", "hi")], model="stream-fixture"
            )
        assert isinstance(failure.value.__cause__.__cause__, httpx.ReadTimeout)
        assert len(requests) == 1


@pytest.mark.asyncio
async def test_http_only_model_uses_read_inactivity_between_buffered_body_reads(
    observed_usage,
):
    payload = json.dumps({"choices": [{"message": {"content": "done"}}]}).encode()

    async def respond(writer):
        headers = f"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {len(payload)}\r\nConnection: close\r\n\r\n"
        await send_bytes(writer, headers.encode())
        for i in range(0, len(payload), 5):
            await asyncio.sleep(0.04)
            await send_bytes(writer, payload[i : i + 5])

    async with (
        provider_socket(respond) as (base, requests),
        httpx.AsyncClient(trust_env=False) as http,
    ):
        model = resolve_candidate("custom", "buffered-fixture", "", base)
        capabilities = replace(model.model.capabilities, streaming=False)
        model = replace(model, model=replace(model.model, capabilities=capabilities))
        client = UnifiedAIClient(
            http_client=http,
            fallback_config=FallbackConfig(inactivity_timeout=0.2, max_retries=0),
        )
        async with asyncio.timeout(4):
            response = await client.call_with_retry(
                [model], [UnifiedMessage("user", "hi")], model="buffered-fixture"
            )
        assert response.content == "done" and not requests[0].get("stream")
        assert observed_usage.await_args.kwargs["call_kind"] == "chat"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider", "chunks", "tool_id", "input_tokens", "output_tokens"),
    [
        (
            "openai",
            [
                {"type": "response.output_text.delta", "delta": "Checking"},
                {
                    "type": "response.output_item.added",
                    "output_index": 1,
                    "item": {
                        "type": "function_call",
                        "id": "fc_native",
                        "call_id": "call_native",
                        "name": "check",
                    },
                },
                {
                    "type": "response.function_call_arguments.delta",
                    "output_index": 1,
                    "item_id": "fc_native",
                    "delta": '{"n"',
                },
                {
                    "type": "response.function_call_arguments.delta",
                    "output_index": 1,
                    "item_id": "fc_native",
                    "delta": ":1}",
                },
                {
                    "type": "response.function_call_arguments.done",
                    "output_index": 1,
                    "item_id": "fc_native",
                    "arguments": '{"n":1}',
                },
                {
                    "type": "response.completed",
                    "response": {"usage": {"input_tokens": 9, "output_tokens": 3}},
                },
            ],
            "call_native",
            9,
            3,
        ),
        (
            "anthropic",
            [
                {"type": "message_start", "message": {"usage": {"input_tokens": 8}}},
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "text", "text": "Checking"},
                },
                {
                    "type": "content_block_start",
                    "index": 1,
                    "content_block": {
                        "type": "tool_use",
                        "id": "toolu_native",
                        "name": "check",
                        "input": {},
                    },
                },
                {
                    "type": "content_block_delta",
                    "index": 1,
                    "delta": {"type": "input_json_delta", "partial_json": '{"n"'},
                },
                {
                    "type": "content_block_delta",
                    "index": 1,
                    "delta": {"type": "input_json_delta", "partial_json": ":1}"},
                },
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "tool_use"},
                    "usage": {"output_tokens": 4},
                },
                {"type": "message_stop"},
            ],
            "toolu_native",
            8,
            4,
        ),
        (
            "google",
            [
                {
                    "candidates": [
                        {
                            "content": {
                                "parts": [
                                    {"text": "Checking"},
                                    {
                                        "functionCall": {
                                            "id": "gemini_native",
                                            "name": "check",
                                            "args": {"n": 1},
                                        }
                                    },
                                ]
                            },
                            "finishReason": "STOP",
                        }
                    ],
                    "usageMetadata": {"promptTokenCount": 6, "candidatesTokenCount": 2},
                },
            ],
            "gemini_native",
            6,
            2,
        ),
    ],
)
async def test_native_response_streams_join_tools_text_and_final_usage(
    provider, chunks, tool_id, input_tokens, output_tokens
):
    def upstream(request):
        assert request.method == "POST"
        return httpx.Response(
            200,
            content=b"".join(event(chunk) for chunk in chunks),
            headers={"Content-Type": "text/event-stream"},
        )

    candidate = resolve_candidate(
        provider, "native-fixture", "fixture", "https://provider.example/v1"
    )
    adapter = get_adapter(candidate.effective_protocol)
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as http:
        response = await complete_provider_response(
            adapter,
            http,
            candidate,
            UnifiedRequest("native-fixture", [UnifiedMessage("user", "Hi")], 128),
            timeout=1,
        )
    assert (
        response.content == "Checking" and response.stop_reason is StopReason.TOOL_USE
    )
    (tool,) = response.tool_calls
    assert (tool.id, tool.name) == (tool_id, "check")
    if provider == "google":
        assert json.loads(tool.arguments) == {"n": 1}
    else:
        assert tool.arguments == '{"n":1}'
    assert (response.usage.input_tokens, response.usage.output_tokens) == (
        input_tokens,
        output_tokens,
    )
