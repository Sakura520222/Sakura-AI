"""Meter real workspace relay frames through the durable billing path."""

import asyncio
import json

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.models.ai_usage_models import AIUsageRecord
from backend.models.billing_models import BillingCallAttempt, BillingTransaction
from backend.services.billing_context import bind_billing_context
from backend.services.billing_service import BillingError, BillingService
from backend.services.codex_responses_meter import CodexResponsesRejected
from backend.services.codex_workspace_responses import CodexWorkspaceResponsesRelay
from sandboxer.src.sakura_ai_sandboxer.codex_approvals import CodexApprovalMode
from sandboxer.src.sakura_ai_sandboxer.codex_tool_policy import ToolWireRejected
from sandboxer.src.sakura_ai_sandboxer.codex_workspace_wire import (
    _REVIEWER_FORMAT,
    project_workspace_request,
)
from sandboxer.src.sakura_ai_sandboxer.errors import RequestConflictError
from sandboxer.src.sakura_ai_sandboxer.managed_provider_broker import (
    ProviderBroker,
    RegisteredProviderStart,
)
from tests.test_codex_responses_meter import (
    _CONTEXT,
    _USAGE,
    _price,
    _upstream_candidate,
)
from tests.test_codex_responses_meter import sql_runtime as runtime_fixture

sql_runtime = runtime_fixture
MODEL = "test-model"
TOOL = {
    "type": "function",
    "name": "exec_command",
    "description": "Run an admitted workspace command",
    "parameters": {"type": "object"},
    "strict": False,
}
GATEWAY_IMAGE_TOOL = {"type": "image_generation", "size": "auto"}
CALL = {
    "type": "function_call",
    "id": "fc_workspace",
    "call_id": "call_workspace",
    "name": "exec_command",
    "arguments": '{"cmd":"printf fixture"}',
    "status": "completed",
}
PATCH_TOOL = {
    "type": "custom",
    "name": "apply_patch",
    "description": "Apply a patch to a fixture file",
    "format": {"type": "text"},
}


def request(*, reviewer=False, continuation=False):
    return {
        "input": [
            {
                "type": "message",
                "role": "user",
                "content": "Write the fixture document",
                "id": "native_user",
            },
            *(
                [
                    CALL,
                    {
                        "type": "function_call_output",
                        "call_id": CALL["call_id"],
                        "output": "fixture",
                    },
                ]
                if continuation
                else []
            ),
        ],
        "model": MODEL,
        "stream": True,
        "store": False,
        "tool_choice": "auto",
        "parallel_tool_calls": True,
        "tools": [TOOL, {**TOOL, "name": "request_user_input"}],
        "client_metadata": {"thread_id": "private_thread"},
        "prompt_cache_key": "private_session",
        **(
            {"text": {"format": _REVIEWER_FORMAT, "verbosity": "low"}}
            if reviewer
            else {}
        ),
    }


def test_workspace_continuation_accepts_opaque_reasoning_and_completed_text_ids():
    payload = request(continuation=True)
    reasoning = {"type": "reasoning", "id": "rs:fixture/1", "summary": []}
    text = {
        "type": "message",
        "id": "msg:fixture/2",
        "status": "completed",
        "role": "assistant",
        "content": [
            {
                "type": "output_text",
                "text": "Updating the file.",
                "annotations": [],
                "logprobs": [],
            }
        ],
    }
    payload["input"][1:1] = [reasoning, text]
    tools = frozenset({"exec_command"})
    result = project_workspace_request(payload, MODEL, CodexApprovalMode.BYPASS, tools)
    assert result["input"][1] == reasoning
    assert result["input"][2] == {
        "type": "message",
        "role": "assistant",
        "content": [{"type": "output_text", "text": "Updating the file."}],
    }
    assert result["input"][3:] == payload["input"][3:]
    reasoning["id"] = "rs\nfixture"
    with pytest.raises(ToolWireRejected, match="input is invalid"):
        project_workspace_request(payload, MODEL, CodexApprovalMode.BYPASS, tools)


def test_workspace_continuation_rejects_nonempty_output_annotations():
    payload = request(continuation=True)
    payload["input"][1:1] = [
        {
            "type": "message",
            "role": "assistant",
            "content": [
                {
                    "type": "output_text",
                    "text": "Fixture.",
                    "annotations": [{"type": "url_citation"}],
                }
            ],
        }
    ]
    with pytest.raises(ToolWireRejected, match="message is not plain text"):
        project_workspace_request(
            payload, MODEL, CodexApprovalMode.ASK, frozenset({"exec_command"})
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("steering", [False, True])
async def test_broker_exposes_only_an_admitted_workspace_stream_replacement(steering):
    broker = ProviderBroker(
        RegisteredProviderStart(
            backend="codex_app_server",
            request_id="fixture-native",
            workspace_key="fixture-workspace",
            task_id=17,
            execution_round=3,
            lease_fingerprint="f" * 64,
            image_digest="sha256:" + "f" * 64,
            model_id=MODEL,
            read_idle_seconds=10.0,
        ),
        maximum_request_bytes=1024 * 1024,
        on_progress=lambda: None,
        workspace_mode=CodexApprovalMode.BYPASS,
        workspace_tools=frozenset({"exec_command"}),
    )
    consumer = asyncio.create_task(anext(broker.open_stream(request())))
    await asyncio.sleep(0)
    first = broker.request(0)
    assert first["state"] == "ready"
    if steering:
        broker.expect_workspace_steering(42)
    consumer.cancel()
    with pytest.raises(asyncio.CancelledError):
        await consumer
    if not steering:
        with pytest.raises(RequestConflictError, match="revoked"):
            broker.status(0)
        return
    assert broker.status(0) == {
        "state": "superseded",
        "ordinal": 0,
        "call_id": first["call_id"],
        "steer_id": 42,
    }
    successor = asyncio.create_task(anext(broker.open_stream(request())))
    try:
        await asyncio.sleep(0)
        assert broker.request(1)["state"] == "ready"
        assert broker.request(1)["call_id"] != first["call_id"]
        assert broker.status(0)["steer_id"] == 42
    finally:
        successor.cancel()
        with pytest.raises(asyncio.CancelledError):
            await successor


def events(ordinal, *, corrupt=False, call=CALL, tools=None, tool_choice=None):
    root = {
        "model": MODEL,
        "id": f"resp-{ordinal}",
        "status": "in_progress",
        "output": [],
    }
    if tools is not None:
        root["tools"] = tools
    if tool_choice is not None:
        root["tool_choice"] = tool_choice
    yield {"type": "response.created", "response": root}
    if tool_choice is not None:
        yield {"type": "response.in_progress", "response": root}
    if ordinal == 0:
        position = {"output_index": 0}
        yield {
            "type": "response.output_item.added",
            **position,
            "item": {**call, "arguments": "", "status": "in_progress"},
        }
        yield {
            "type": "response.function_call_arguments.delta",
            **position,
            "item_id": call["id"],
            "delta": call["arguments"],
        }
        yield {
            "type": "response.function_call_arguments.done",
            **position,
            "item_id": call["id"],
            "arguments": call["arguments"],
        }
        yield {"type": "response.output_item.done", **position, "item": call}
        output = [{**call, "arguments": "{}"} if corrupt else call]
    else:
        text = '{"outcome":"allow"}' if ordinal == 1 else "Fixture completed."
        yield {"type": "response.output_text.delta", "delta": text}
        output = [
            {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": text}],
            }
        ]
    yield {
        "type": "response.completed",
        "response": {**root, "status": "completed", "output": output, "usage": _USAGE},
    }


class _Stream(httpx.AsyncByteStream):
    def __init__(self, frames):
        self.frames = frames

    async def __aiter__(self):
        for frame in self.frames:
            yield b"data: " + json.dumps(frame).encode() + b"\n\n"


def relay(tool_name="exec_command"):
    async def allowed():
        return True

    return CodexWorkspaceResponsesRelay(
        task_id=17,
        execution_round=2,
        session_id="workspace_fixture",
        mode=CodexApprovalMode.AUTO,
        allowed_tools=frozenset({tool_name}),
        candidate=_upstream_candidate(),
        billing=_CONTEXT,
        check_live=allowed,
        cancel_event=asyncio.Event(),
    )


@pytest.mark.asyncio
async def test_workspace_reviewer_and_continuation_each_settle_and_never_resend(
    sql_runtime,
):
    factory, engine, _ = sql_runtime
    price, _ = await _price(sql_runtime)
    routed = []
    emitted = []
    progress = []

    def upstream(incoming):
        ordinal = len(routed)
        projected = json.loads(incoming.content)
        assert projected["tools"] == [TOOL]
        assert projected["tool_choice"] == {
            "type": "allowed_tools",
            "mode": "auto",
            "tools": [{"type": "function", "name": "exec_command"}],
        }
        assert (
            "client_metadata" not in projected and "prompt_cache_key" not in projected
        )
        assert "id" not in projected["input"][0]
        with Session(engine) as db:
            attempts = db.scalars(select(BillingCallAttempt)).all()
            assert len(attempts) == ordinal + 1
            assert sum(attempt.state == "started" for attempt in attempts) == 1
        routed.append(projected)
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            stream=_Stream(
                events(
                    ordinal,
                    tools=[
                        *(
                            {**tool, "output_schema": None}
                            for tool in projected["tools"]
                        ),
                        GATEWAY_IMAGE_TOOL,
                    ],
                    tool_choice=projected["tool_choice"],
                )
            ),
        )

    async def publish(event):
        if "response" in event:
            assert event["response"]["tools"] == [TOOL]
            assert event["response"]["tool_choice"] == "auto"
        if event.get("item", {}).get("type") == "function_call":
            with Session(engine) as db:
                assert (
                    db.scalars(select(BillingCallAttempt)).one().state == "usage_known"
                )
                assert db.scalars(select(AIUsageRecord)).one().usage_complete
        emitted.append(event["type"])

    async def read_progress():
        progress.append(True)

    worker = relay()
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        with bind_billing_context(_CONTEXT):
            for index, payload in enumerate(
                (request(), request(reviewer=True), request(continuation=True))
            ):
                await worker.forward(
                    index,
                    payload,
                    client=client,
                    emit=publish,
                    emit_read_progress=read_progress,
                )
            with pytest.raises(CodexResponsesRejected, match="sequence"):
                await worker.forward(
                    1, request(reviewer=True), client=client, emit=publish
                )
            forged = request(continuation=True)
            forged["input"][1] = {**CALL, "arguments": '{"cmd":"printf different"}'}
            with pytest.raises(
                CodexResponsesRejected, match="unverified provider tool call"
            ):
                await worker.forward(3, forged, client=client, emit=publish)
            with pytest.raises(BillingError) as duplicate:
                await relay().forward(0, request(), client=client, emit=publish)
            assert duplicate.value.code == "duplicate_actual_request"
    assert (
        "format" in routed[1]["text"]
        and routed[2]["input"][-1]["type"] == "function_call_output"
    )
    assert len(routed) == emitted.count("response.completed") == 3
    assert emitted.count("response.in_progress") == 3
    assert progress
    async with factory() as db:
        await BillingService(db).finish_operation(_CONTEXT.operation_id, "completed")
        await db.commit()
    with Session(engine) as db:
        rows = db.scalars(select(BillingCallAttempt)).all()
        assert len(rows) == 3 and all(row.price_profile_id == price for row in rows)
        records = db.scalars(select(AIUsageRecord)).all()
        assert len(records) == 3 and sum(item.input_tokens for item in records) == 3000
        debit = db.scalars(
            select(BillingTransaction).where(BillingTransaction.kind == "consumption")
        ).one()
        assert debit.operation_id == _CONTEXT.operation_id and debit.delta_units < 0


@pytest.mark.asyncio
async def test_workspace_projects_native_patch_result_as_inline_function_output(
    sql_runtime,
):
    await _price(sql_runtime)
    patch = "*** Begin Patch\n*** Add File: fixture.md\n+Fixture\n*** End Patch"
    call = {**CALL, "name": "apply_patch", "arguments": json.dumps({"patch": patch})}
    emitted = []
    routed = []

    def upstream(incoming):
        ordinal = len(routed)
        routed.append(json.loads(incoming.content))
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            stream=_Stream(events(ordinal, call=call)),
        )

    async def publish(event):
        emitted.append(event)

    initial = {**request(), "tools": [PATCH_TOOL]}
    worker = relay("apply_patch")
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        with bind_billing_context(_CONTEXT):
            await worker.forward(0, initial, client=client, emit=publish)
            (native_call,) = emitted[-1]["response"]["output"]
            assert native_call["type"] == "custom_tool_call"
            native_output = {
                "type": "custom_tool_call_output",
                "id": "ctco_native_fixture",
                "call_id": native_call["call_id"],
                "output": "Fixture written",
            }
            await worker.forward(
                1,
                {**initial, "input": [*initial["input"], native_call, native_output]},
                client=client,
                emit=publish,
            )

    projected_call, projected_output = routed[1]["input"][-2:]
    assert projected_call["type"] == "function_call"
    assert json.loads(projected_call["arguments"]) == {"patch": patch}
    assert projected_output == {
        "type": "function_call_output",
        "call_id": call["call_id"],
        "output": "Fixture written",
    }
    assert emitted[-1]["type"] == "response.completed"


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["exec_command", "apply_patch"])
async def test_unverified_workspace_tool_frames_never_reach_the_native_executor(
    sql_runtime, tool_name
):
    await _price(sql_runtime)
    emitted = []
    payload = request()
    call = CALL
    if tool_name == "apply_patch":
        payload["tools"] = [PATCH_TOOL]
        call = {
            **CALL,
            "name": tool_name,
            "arguments": json.dumps(
                {
                    "patch": "*** Begin Patch\n*** Add File: fixture.md\n+Fixture\n*** End Patch"
                }
            ),
        }

    def upstream(_):
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            stream=_Stream(events(0, corrupt=True, call=call)),
        )

    async def publish(event):
        emitted.append(event["type"])

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        with bind_billing_context(_CONTEXT):
            worker = relay(tool_name)
            with pytest.raises(CodexResponsesRejected, match="terminal effect"):
                await worker.forward(0, payload, client=client, emit=publish)
            with pytest.raises(CodexResponsesRejected, match="sequence"):
                await worker.forward(
                    1, request(continuation=True), client=client, emit=publish
                )
    assert emitted == ["response.created"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changes",
    [
        {"tools": [{**TOOL, "output_schema": {"type": "string"}}]},
        {"tools": [TOOL, {"type": "web_search"}]},
        {"tools": [TOOL, GATEWAY_IMAGE_TOOL], "tool_choice": None},
        {"tool_choice": "auto"},
    ],
    ids=[
        "unrequested-schema",
        "provider-added-tool",
        "unverified-image-tool",
        "unrestricted-choice",
    ],
)
async def test_workspace_rejects_changes_to_the_provider_tool_scope(
    sql_runtime, changes
):
    await _price(sql_runtime)
    emitted = []

    def upstream(incoming):
        request_body = json.loads(incoming.content)
        echoed = {
            "tools": request_body["tools"],
            "tool_choice": request_body["tool_choice"],
            **changes,
        }
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            stream=_Stream(events(0, **echoed)),
        )

    async def publish(event):
        emitted.append(event)

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        with bind_billing_context(_CONTEXT):
            with pytest.raises(CodexResponsesRejected, match="outside its tool scope"):
                await relay().forward(0, request(), client=client, emit=publish)

    assert emitted == []


@pytest.mark.asyncio
async def test_workspace_does_not_forward_an_image_tool_item(sql_runtime):
    await _price(sql_runtime)
    emitted = []

    def upstream(incoming):
        request_body = json.loads(incoming.content)
        created = next(
            events(
                0,
                tools=[*request_body["tools"], GATEWAY_IMAGE_TOOL],
                tool_choice=request_body["tool_choice"],
            )
        )
        image_item = {
            "type": "response.output_item.added",
            "output_index": 0,
            "item": {"id": "ig_fixture", "type": "image_generation_call"},
        }
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            stream=_Stream([created, image_item]),
        )

    async def publish(event):
        emitted.append(event["type"])

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        with bind_billing_context(_CONTEXT):
            with pytest.raises(CodexResponsesRejected, match="workspace tool identity"):
                await relay().forward(0, request(), client=client, emit=publish)

    assert emitted == ["response.created"]
