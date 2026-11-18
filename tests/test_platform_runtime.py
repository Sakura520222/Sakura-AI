import asyncio

import pytest

from backend.services.platform_runtime import (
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
    assert result["version"] == result["expected_version"] == runtime.descriptor()["version"]


@pytest.mark.asyncio
async def test_pi_uses_metered_model_callback_and_refreshed_tool_permissions():
    invokes = []
    callbacks = []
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

    runtime = get_platform_runtime()
    result = await runtime.run(
        messages=[{"role": "user", "content": "Check the task."}],
        tools=[],
        invoke_model=model,
        invoke_tool=tool,
        refresh_tools=refresh_tools,
        on_event=events.append,
    )
    assert result.backend == "pi"
    assert result.finish_reason == "stop"
    assert callbacks == [call("approved", "platform_lookup")]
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
async def test_pi_terminal_tool_blocks_later_effects_from_same_model_turn():
    invoked = []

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

    result = await get_platform_runtime().run(
        messages=[{"role": "user", "content": "Complete the task."}],
        tools=[schema("finish_task"), schema("mutate")],
        invoke_model=model,
        invoke_tool=tool,
    )
    assert invoked == ["model", "finish"]
    assert result.finish_reason == "tool_completed"
    assert result.messages[-1]["tool_call_id"] == "after"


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


@pytest.mark.asyncio
async def test_pi_cancellation_drains_the_python_callback():
    started = asyncio.Event()
    settled = asyncio.Event()
    cancel = asyncio.Event()

    async def model(_messages, _tools):
        started.set()
        try:
            await asyncio.Future()
        finally:
            settled.set()

    async def tool(_request):
        raise AssertionError("No tool was admitted")

    execution = asyncio.create_task(
        get_platform_runtime().run(
            messages=[{"role": "user", "content": "Try this."}],
            tools=[],
            invoke_model=model,
            invoke_tool=tool,
            cancel_event=cancel,
        )
    )
    await asyncio.wait_for(started.wait(), timeout=10)
    cancel.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(execution, timeout=10)
    assert settled.is_set()
