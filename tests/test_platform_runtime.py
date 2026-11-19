import asyncio
import json
from types import SimpleNamespace

import pytest

from backend.services import platform_runtime
from backend.services.platform_runtime import (
    PlatformRuntimeError,
    RuntimeReply,
    RuntimeToolReply,
    get_platform_runtime,
)

pytestmark = pytest.mark.skipif(
    not get_platform_runtime().available(),
    reason="install the pinned Pi package to exercise the native runtime",
)


def schema(name: str) -> dict:
    return {
        "type": "function",
        "function": {"name": name, "parameters": {"type": "object"}},
    }


def call(ident: str, name: str) -> dict:
    return {
        "id": ident,
        "type": "function",
        "function": {"name": name, "arguments": "{}"},
    }


@pytest.mark.asyncio
async def test_probe_confirms_the_installed_pi_bridge_protocol_and_version():
    runtime = get_platform_runtime()
    result = await runtime.probe()
    assert result["state"] == "ready"
    assert result["protocol"] == 1
    assert (
        result["version"]
        == result["expected_version"]
        == runtime.descriptor()["version"]
    )


@pytest.mark.parametrize("gated", [False, True])
@pytest.mark.asyncio
async def test_pi_uses_metered_model_callback_and_refreshed_tool_permissions(gated):
    invokes = []
    callbacks = []
    permissions = []
    events = []
    approvals = [[schema("platform_lookup")], []]

    async def refresh_tools():
        return approvals.pop(0)

    async def model(messages, tools):
        invokes.append((messages, tools))
        if len(invokes) == 1:
            return {
                "role": "assistant",
                "tool_calls": [
                    call("unknown", "not_registered"),
                    call("approved", "platform_lookup"),
                ],
            }
        return {"role": "assistant", "content": "Verified."}

    async def tool(request):
        callbacks.append(request)
        return {
            "role": "tool",
            "tool_call_id": request["id"],
            "content": "Existing platform tool response.",
        }

    async def authorize(request):
        permissions.append(request)
        return True

    runtime = get_platform_runtime()
    result = await runtime.run(
        messages=[{"role": "user", "content": "Check the task."}],
        tools=[],
        invoke_model=model,
        invoke_tool=tool,
        before_tool=authorize if gated else None,
        refresh_tools=refresh_tools,
        on_event=events.append,
    )
    assert result.backend == "pi"
    assert result.finish_reason == "stop"
    assert callbacks == [call("approved", "platform_lookup")]
    assert permissions == (callbacks if gated else [])
    assert invokes[0][1] == [schema("platform_lookup")]
    assert invokes[1][1] == []
    assert [
        message["tool_call_id"]
        for message in invokes[1][0]
        if message["role"] == "tool"
    ] == [
        "unknown",
        "approved",
    ]
    assert [
        event["rejected"] for event in events if event["type"] == "tool_result"
    ] == [True, False]
    assert result.messages[-1]["content"] == "Verified."


@pytest.mark.asyncio
async def test_pi_requests_each_native_tool_permission_before_effect():
    chronology = []
    events = []
    first = call("first", "lookup")
    first["function"]["arguments"] = '{"path":"README.md"}'
    denied = call("denied", "lookup")
    last = call("last", "lookup")
    tool_results = [
        {"role": "tool", "tool_call_id": "first", "content": '{"path":"README.md"}'},
        {
            "role": "tool",
            "tool_call_id": "denied",
            "content": "Tool execution was not approved.",
        },
        {"role": "tool", "tool_call_id": "last", "content": "{}"},
    ]

    async def model(messages, _tools):
        if len(messages) == 1:
            return {"role": "assistant", "tool_calls": [first, denied, last]}
        assert messages[2:] == tool_results
        return {"role": "assistant", "content": "Verified."}

    async def authorize(request):
        chronology.append(("permission", request["id"]))
        request["function"]["arguments"] = '{"path":"other"}'
        return request["id"] != "denied"

    async def tool(request):
        chronology.append(("effect", request["id"]))
        return {
            "role": "tool",
            "tool_call_id": request["id"],
            "content": request["function"]["arguments"],
        }

    async def batch(_requests):
        raise AssertionError("A gated call must not use the batch executor")

    result = await get_platform_runtime().run(
        messages=[{"role": "user", "content": "Check the task."}],
        tools=[schema("lookup")],
        invoke_model=model,
        invoke_tool=tool,
        before_tool=authorize,
        invoke_tool_batch=batch,
        parallel_tool=lambda _name: True,
        on_event=events.append,
    )

    assert chronology == [
        ("permission", "first"),
        ("effect", "first"),
        ("permission", "denied"),
        ("permission", "last"),
        ("effect", "last"),
    ]
    assert result.messages[1:4] == tool_results
    assert result.finish_reason == "stop"
    assert [
        event["call"]["id"] for event in events if event["type"] == "tool_started"
    ] == [
        "first",
        "last",
    ]
    (rejected,) = (event for event in events if event.get("rejected"))
    assert rejected["message"] == tool_results[1]
    assert rejected["is_error"] is True


@pytest.mark.parametrize(
    ("frames", "error", "approvals"),
    [
        ([{"type": "tool", "ids": ["one"]}], "without permission", []),
        (
            [{"type": "tool_permission", "id": "two"}],
            "permission for an unadmitted tool call",
            [],
        ),
        (
            [{"type": "tool_permission", "id": "one"}] * 2,
            "permission for an unadmitted tool call",
            ["one"],
        ),
        (
            [
                {"type": "tool_permission", "id": "one"},
                {"type": "tool", "ids": ["one", "two"]},
            ],
            "without permission",
            ["one"],
        ),
    ],
)
@pytest.mark.asyncio
async def test_pi_host_rejects_tool_protocol_permission_bypass(
    monkeypatch, frames, error, approvals
):
    reader = asyncio.StreamReader()
    runtime = get_platform_runtime()
    outgoing = []
    requested = []
    for frame in [
        {"type": "ready", "protocol": 1, "version": runtime.descriptor()["version"]},
        {"type": "model"},
        *frames,
    ]:
        reader.feed_data((json.dumps(frame) + "\n").encode())
    reader.feed_eof()

    async def write(_writer, frame):
        outgoing.append(frame)

    async def model(_messages, _tools):
        return {
            "role": "assistant",
            "tool_calls": [call("one", "lookup"), call("two", "lookup")],
        }

    async def authorize(request):
        requested.append(request["id"])
        return True

    async def effect(_request):
        raise AssertionError(
            "The host must stop a mismatched tool frame before effects"
        )

    monkeypatch.setattr(platform_runtime, "_write_frame", write)
    with pytest.raises(PlatformRuntimeError, match=error):
        await runtime._drive(
            SimpleNamespace(stdout=reader, stdin=None),
            messages=[{"role": "user", "content": "Check the task."}],
            tools=[schema("lookup")],
            invoke_model=model,
            invoke_tool=effect,
            before_model=None,
            before_tool=authorize,
            max_turns=None,
            on_event=None,
            refresh_tools=None,
            invoke_tool_batch=None,
            parallel_tool=None,
        )
    assert requested == approvals
    assert [frame for frame in outgoing if frame["type"] == "tool_permission"] == [
        {"type": "tool_permission", "id": ident, "allowed": True} for ident in approvals
    ]


@pytest.mark.parametrize("gated", [False, True])
@pytest.mark.asyncio
async def test_pi_terminal_tool_blocks_later_effects_from_same_model_turn(gated):
    invoked = []
    permissions = []

    async def model(_messages, _tools):
        invoked.append("model")
        return {
            "role": "assistant",
            "tool_calls": [call("finish", "finish_task"), call("after", "mutate")],
        }

    async def tool(request):
        invoked.append(request["id"])
        return RuntimeToolReply(
            {"role": "tool", "tool_call_id": request["id"], "content": "Done."},
            terminate=True,
        )

    async def authorize(request):
        permissions.append(request["id"])
        return True

    result = await get_platform_runtime().run(
        messages=[{"role": "user", "content": "Complete the task."}],
        tools=[schema("finish_task"), schema("mutate")],
        invoke_model=model,
        invoke_tool=tool,
        before_tool=authorize if gated else None,
    )
    assert invoked == ["model", "finish"]
    assert permissions == (["finish"] if gated else [])
    assert result.finish_reason == "tool_completed"
    assert result.messages[-1]["tool_call_id"] == "after"
    assert result.messages[-1]["content"] == "An earlier tool completed the workflow."


@pytest.mark.asyncio
async def test_pi_bounds_native_continuations_and_never_executes_truncated_calls():
    turns = []
    effects = []

    async def model(messages, _tools):
        turns.append(messages)
        if len(turns) == 1:
            return RuntimeReply(
                {"role": "assistant", "content": "Text."},
                continue_with={"role": "user", "content": "Continue."},
            )
        return RuntimeReply(
            {"role": "assistant", "tool_calls": [call("cut-off", "mutate")]},
            stop_reason="max_tokens",
        )

    async def tool(request):
        effects.append(request)
        raise AssertionError("A truncated tool call must never run")

    result = await get_platform_runtime().run(
        messages=[{"role": "user", "content": "Try this."}],
        tools=[schema("mutate")],
        invoke_model=model,
        invoke_tool=tool,
        max_turns=2,
    )
    assert turns[1][-1]["content"] == "Continue."
    assert result.finish_reason == "turn_limit"
    assert effects == []


@pytest.mark.parametrize("phase", ["model", "permission"])
@pytest.mark.asyncio
async def test_pi_cancellation_drains_the_python_callback(phase):
    started = asyncio.Event()
    settled = asyncio.Event()
    cancel = asyncio.Event()

    async def block():
        started.set()
        try:
            await asyncio.Future()
        finally:
            settled.set()

    async def model(_messages, _tools):
        if phase == "model":
            await block()
        return {"role": "assistant", "tool_calls": [call("one", "lookup")]}

    async def authorize(_request):
        await block()
        return True

    async def tool(_request):
        raise AssertionError("No tool was admitted")

    execution = asyncio.create_task(
        get_platform_runtime().run(
            messages=[{"role": "user", "content": "Try this."}],
            tools=[schema("lookup")],
            invoke_model=model,
            invoke_tool=tool,
            before_tool=authorize if phase == "permission" else None,
            cancel_event=cancel,
        )
    )
    await asyncio.wait_for(started.wait(), timeout=10)
    cancel.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(execution, timeout=10)
    assert settled.is_set()
