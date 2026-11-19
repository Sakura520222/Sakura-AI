"""The tool broker releases a second slot only for attested native evidence."""

import asyncio
from contextlib import aclosing

import pytest
from sakura_ai_sandboxer.codex_enrollment import codex_provider_call_id
from sakura_ai_sandboxer.codex_tool_policy import CodexReadToolSpec, ToolWireRejected
from sakura_ai_sandboxer.errors import PolicyDeniedError, RequestConflictError
from sakura_ai_sandboxer.managed_protocol import validate_input
from sakura_ai_sandboxer.managed_provider_broker import (
    ProviderBroker,
    ProviderFrame,
    RegisteredProviderStart,
)

_MODEL = "fixture-model"
_TOOL = CodexReadToolSpec(
    name="sakura_fixture_symbol",
    description="Read a symbol in the arithmetic fixture.",
    input_schema={
        "type": "object",
        "properties": {"symbol": {"type": "string"}},
        "required": ["symbol"],
        "additionalProperties": False,
    },
)


def _registration():
    return RegisteredProviderStart(
        backend="codex_app_server",
        request_id="c" * 32,
        workspace_key="fixture-read-tool",
        task_id=17,
        execution_round=2,
        lease_fingerprint="f" * 64,
        image_digest="sha256:" + "f" * 64,
        model_id=_MODEL,
        read_idle_seconds=10.0,
        read_tool=_TOOL,
    )


def _request():
    return {
        "model": _MODEL,
        "input": [
            {
                "role": "user",
                "type": "message",
                "content": [{"type": "input_text", "text": "Find fixture_add."}],
            }
        ],
        "stream": True,
        "store": False,
        "tools": [_TOOL.provider()],
        "client_metadata": {
            "thread_id": "thread_fixture",
            "session_id": "thread_fixture",
            "turn_id": "turn_fixture",
            "root_turn_id": "turn_fixture",
        },
        "tool_choice": "auto",
        "parallel_tool_calls": False,
        "prompt_cache_key": "fixture",
        "include": [],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("with_reasoning", [False, True])
async def test_only_the_exact_native_result_opens_one_new_billing_slot(with_reasoning):
    registration = _registration()
    broker = ProviderBroker(
        registration, maximum_request_bytes=65536, on_progress=lambda: None
    )
    initial = _request()
    provider_item = {
        "type": "function_call",
        "id": "fc_fixture",
        "call_id": "call_fixture",
        "name": _TOOL.name,
        "arguments": '{"symbol":"fixture_add"}',
        "status": "completed",
    }
    result_text = "fixture_add is defined in arithmetic.py"
    result_item = {
        "type": "function_call_output",
        "id": "fco_01234567-abcd-7123-8123-123456abcdef",
        "call_id": provider_item["call_id"],
        "output": result_text,
    }
    provider_output, native_output = [provider_item], [provider_item]
    if with_reasoning:
        reasoning = {
            "type": "reasoning",
            "id": "rs_fixture:provider",
            "summary": [{"type": "summary_text", "text": "Use the fixture lookup."}],
        }
        provider_output.insert(0, {**reasoning, "status": "completed"})
        native_output.insert(
            0, {**reasoning, "content": None, "encrypted_content": None}
        )
    continuation = {
        **initial,
        "input": [*initial["input"], *native_output, result_item],
    }
    native = {
        "id": 4,
        "method": "item/tool/call",
        "params": {
            "threadId": "thread_fixture",
            "turnId": "turn_fixture",
            "callId": provider_item["call_id"],
            "tool": _TOOL.name,
            "arguments": {"symbol": "fixture_add"},
            "namespace": None,
        },
    }
    first_id = broker.call_id
    first_response = {"id": "resp_fixture", "model": _MODEL, "output": []}
    async with aclosing(broker.open_stream(initial)) as first:
        waiting = asyncio.create_task(anext(first))
        await asyncio.sleep(0)
        assert broker.request()["payload"]["tools"] == [_TOOL.provider()]
        events = [
            {"type": "response.created", "response": first_response},
            {
                "type": "response.output_item.added",
                "output_index": 0,
                "item": {**provider_item, "arguments": "", "status": "in_progress"},
            },
            {
                "type": "response.function_call_arguments.done",
                "output_index": 0,
                "item_id": provider_item["id"],
                "name": _TOOL.name,
                "arguments": provider_item["arguments"],
            },
            {
                "type": "response.output_item.done",
                "output_index": 0,
                "item": provider_item,
            },
        ]
        for sequence, event in enumerate(events):
            assert (
                broker.publish(
                    ProviderFrame(
                        call_id=first_id, sequence=sequence, kind="event", event=event
                    )
                )["state"]
                == "accepted"
            )
            assert b"data:" in await waiting
            waiting = asyncio.create_task(anext(first))
            await asyncio.sleep(0)
        assert broker.observe_native_call(native) is False
        assert (
            broker.publish(
                ProviderFrame(
                    call_id=first_id,
                    sequence=4,
                    kind="event",
                    event={
                        "type": "response.completed",
                        "response": {
                            **first_response,
                            "status": "completed",
                            "output": provider_output,
                        },
                    },
                )
            )["state"]
            == "accepted"
        )
        assert not waiting.done()
        assert broker.observe_native_call(native) is False
        terminal = ProviderFrame(call_id=first_id, sequence=5, kind="completed")
        broker.publish(terminal)
        assert b"response.completed" in await waiting
        with pytest.raises(StopAsyncIteration):
            await anext(first)

    assert broker.state() == "pending"
    async with aclosing(broker.open_stream(continuation)) as premature:
        with pytest.raises(ToolWireRejected):
            await anext(premature)
    with pytest.raises(PolicyDeniedError):
        broker.observe_native_call(
            {**native, "params": {**native["params"], "turnId": "another_turn"}}
        )
    assert broker.observe_native_call(native) is True
    reply = {
        "id": 4,
        "result": {
            "success": True,
            "contentItems": [{"type": "inputText", "text": result_text}],
        },
    }
    broker.admit_native_reply(reply)
    with pytest.raises(PolicyDeniedError):
        broker.admit_native_reply(reply)
    tampered = {
        **continuation,
        "input": [
            *initial["input"],
            *native_output,
            {**result_item, "output": "wrong result"},
        ],
    }
    async with aclosing(broker.open_stream(tampered)) as rejected:
        with pytest.raises(ToolWireRejected):
            await anext(rejected)
    if with_reasoning:
        changed_reasoning = continuation["input"].copy()
        changed_reasoning[-3] = {**native_output[0], "summary": []}
        async with aclosing(
            broker.open_stream({**continuation, "input": changed_reasoning})
        ) as rejected:
            with pytest.raises(ToolWireRejected):
                await anext(rejected)

    async with aclosing(broker.open_stream(continuation)) as second:
        waiting = asyncio.create_task(anext(second))
        await asyncio.sleep(0)
        request = broker.request()
        second_id = codex_provider_call_id(
            17, 2, registration.request_id, continuation=True
        )
        assert second_id != first_id and request["call_id"] == second_id
        assert request["payload"]["tools"] == []
        assert request["payload"]["input"] == [
            *initial["input"],
            *provider_output,
            result_item,
        ]
        assert request["payload"]["input"][-1] == result_item
        assert broker.publish(terminal) == {"state": "accepted", "sequence": 5}
        second_response = {"id": "resp_second", "model": _MODEL, "output": []}
        broker.publish(
            ProviderFrame(
                call_id=second_id,
                sequence=0,
                kind="event",
                event={"type": "response.created", "response": second_response},
            )
        )
        assert b"resp_second" in await waiting
        waiting = asyncio.create_task(anext(second))
        broker.publish(
            ProviderFrame(
                call_id=second_id,
                sequence=1,
                kind="event",
                event={
                    "type": "response.completed",
                    "response": {**second_response, "status": "completed"},
                },
            )
        )
        broker.publish(ProviderFrame(call_id=second_id, sequence=2, kind="completed"))
        assert b"response.completed" in await waiting
        with pytest.raises(StopAsyncIteration):
            await anext(second)
    assert broker.state() == "finished"
    async with aclosing(broker.open_stream(continuation)) as repeated:
        with pytest.raises(RequestConflictError):
            await anext(repeated)


def test_successful_tool_reply_does_not_pass_on_the_text_lane():
    reply = b'{"id":4,"result":{"success":true,"contentItems":[{"type":"inputText","text":"fixture"}]}}\n'
    with pytest.raises(PolicyDeniedError):
        validate_input(reply, 2048, frozenset({_MODEL}))
    validate_input(reply, 2048, frozenset({_MODEL}), read_tool=_TOOL)
