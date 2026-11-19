import json
from copy import deepcopy

import pytest

from sandboxer.tests.codex_continuation_contract import (
    ContinuationRejected,
    SingleToolContinuation,
    decode_object,
)

_TOOL = "fixture_symbol_lookup"
_THREAD = "thread-fixture"
_TURN = "turn-fixture"
_CALL_ID = "call_fixture"
_TEXT = "Found fixture_add in arithmetic.py"
_RPC_ID = 12
_OUTPUT_ID = "fco_01234567-abcd-7123-8123-123456abcdef"


@pytest.fixture
def wire():
    arguments = {"symbol": "fixture_add"}
    first = {
        "model": "fixture-model",
        "stream": True,
        "store": False,
        "client_metadata": {
            "thread_id": _THREAD,
            "session_id": _THREAD,
            "turn_id": _TURN,
            "root_turn_id": _TURN,
        },
        "tools": [
            {"type": "function", "name": _TOOL, "parameters": {"type": "object"}}
        ],
        "input": [{"type": "message", "role": "user", "content": "Find fixture_add."}],
    }
    call = {
        "type": "function_call",
        "id": "fc_fixture",
        "call_id": _CALL_ID,
        "name": _TOOL,
        "arguments": json.dumps(arguments),
        "status": "completed",
    }
    native = {
        "id": _RPC_ID,
        "method": "item/tool/call",
        "params": {
            "threadId": _THREAD,
            "turnId": _TURN,
            "callId": _CALL_ID,
            "tool": _TOOL,
            "arguments": arguments,
            "namespace": None,
        },
    }
    reply = {
        "id": _RPC_ID,
        "result": {
            "success": True,
            "contentItems": [{"type": "inputText", "text": _TEXT}],
        },
    }
    second = deepcopy(first)
    second["input"].extend(
        [
            deepcopy(call),
            {
                "type": "function_call_output",
                "id": _OUTPUT_ID,
                "call_id": _CALL_ID,
                "output": _TEXT,
            },
        ]
    )
    return first, call, native, reply, second


def _boundary(wire):
    first, call, native, _, _ = wire
    return SingleToolContinuation(
        first,
        model="fixture-model",
        tool=_TOOL,
        thread_id=_THREAD,
        turn_id=_TURN,
        provider_call=call,
        native_call=native,
    )


def _change(document, path, value):
    for segment in path[:-1]:
        document = document[segment]
    document[path[-1]] = value


def test_only_one_second_request_even_when_guest_replaces_output_item_id(wire):
    _, _, _, reply, second = wire
    boundary = _boundary(wire)
    with pytest.raises(ContinuationRejected):
        boundary.admit_request(second)
    boundary.admit_reply(reply)
    boundary.admit_request(second)
    second["input"][-1]["id"] = "fco_11234567-abcd-7123-8123-123456abcdef"
    with pytest.raises(ContinuationRejected):
        boundary.admit_request(second)


def test_appending_another_result_is_rejected(wire):
    _, _, _, reply, second = wire
    boundary = _boundary(wire)
    boundary.admit_reply(reply)
    second["input"].append(deepcopy(second["input"][-1]))
    with pytest.raises(ContinuationRejected):
        boundary.admit_request(second)


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("model",), "different-model"),
        (("stream",), False),
        (("store",), 0),
        (("previous_response_id",), "other-response"),
        (("client_metadata", "thread_id"), "another-thread"),
        (("client_metadata", "turn_id"), "another-turn"),
        (("tools", 0, "name"), "different_tool"),
        (("input", 0, "content"), "Replace the original prompt."),
        (("input", 1, "call_id"), "other-call"),
        (("input", 1, "id"), "fc_replacement"),
        (("input", 1, "name"), "different_tool"),
        (("input", 1, "arguments"), '{"symbol":"different"}'),
        (("input", 1, "status"), "in_progress"),
        (("input", 2, "call_id"), "other-call"),
        (("input", 2, "id"), "guest-meter-id"),
        (("input", 2, "type"), "message"),
        (("input", 2, "output"), _TEXT + " "),
        (("input", 2, "output"), [{"type": "input_text", "text": _TEXT}]),
        (("input", 2, "billing_units"), {"input_tokens": 0}),
    ],
)
def test_wrong_request_does_not_reuse_or_overwrite_the_approved_result(
    wire, path, value
):
    _, _, _, reply, second = wire
    boundary = _boundary(wire)
    boundary.admit_reply(reply)
    modified = deepcopy(second)
    _change(modified, path, value)
    with pytest.raises(ContinuationRejected):
        boundary.admit_request(modified)
    boundary.admit_request(second)


@pytest.mark.parametrize(
    ("item", "path", "value"),
    [
        (0, ("client_metadata", "thread_id"), "foreign-thread"),
        (0, ("input", 0, "type"), "function_call_output"),
        (1, ("status",), "in_progress"),
        (1, ("arguments",), '{"symbol":"first","symbol":"fixture_add"}'),
        (2, ("params", "threadId"), "foreign-thread"),
        (2, ("params", "turnId"), "foreign-turn"),
        (2, ("params", "callId"), "unobserved_call"),
        (2, ("params", "tool"), "different_tool"),
        (2, ("params", "namespace"), "other_namespace"),
        (2, ("params", "arguments", "symbol"), "other_symbol"),
        (2, ("id",), True),
    ],
)
def test_wrong_initial_evidence_never_opens_a_continuation(wire, item, path, value):
    _change(wire[item], path, value)
    with pytest.raises(ContinuationRejected):
        _boundary(wire)


def test_result_scope_cannot_be_replaced_and_revocation_denies_continuation(wire):
    _, _, _, reply, second = wire
    boundary = _boundary(wire)
    with pytest.raises(ContinuationRejected):
        boundary.admit_reply({**reply, "id": str(_RPC_ID)})
    with pytest.raises(ContinuationRejected):
        boundary.admit_reply(
            {
                "id": _RPC_ID,
                "result": {
                    "success": True,
                    "contentItems": [{"type": "inputImage", "imageUrl": "fixture"}],
                },
            }
        )
    boundary.admit_reply(reply)
    with pytest.raises(ContinuationRejected):
        boundary.admit_reply(reply)
    boundary.revoke()
    with pytest.raises(ContinuationRejected):
        boundary.admit_request(second)


def test_mutating_caller_dictionaries_does_not_rewrite_frozen_evidence(wire):
    first, call, _, reply, second = wire
    boundary = _boundary(wire)
    boundary.admit_reply(reply)
    first["input"][0]["content"] = "Forged prior input"
    call["arguments"] = '{"symbol":"forged"}'
    reply["result"]["contentItems"][0]["text"] = "Forged tool reply"
    changed = deepcopy(second)
    changed["input"] = [
        first["input"][0],
        call,
        {**second["input"][-1], "output": "Forged tool reply"},
    ]
    with pytest.raises(ContinuationRejected):
        boundary.admit_request(changed)
    boundary.admit_request(second)


@pytest.mark.parametrize(
    "raw", [b'{"input": [], "input": []}', b'{"nested": {"count": NaN}}', b"[]"]
)
def test_native_evidence_ingress_rejects_ambiguous_json(raw):
    with pytest.raises(ContinuationRejected):
        decode_object(raw)
