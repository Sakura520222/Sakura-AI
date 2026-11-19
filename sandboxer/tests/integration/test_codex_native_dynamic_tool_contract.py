"""Opt-in proof of the pinned native RPC through a synthetic, no-network carrier.

The fixture is deliberately independent of the registered production provider
broker. It executes one constant symbol lookup and leaves the product lanes closed.
"""

import asyncio
import json
import os
import re
import socket
import struct
import sys
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4

import pytest

from sandboxer.tests.codex_continuation_contract import (
    SingleToolContinuation,
    decode_object,
)

_MODEL = "gpt-5.5"
_TOOL = "sakura_fixture_lookup_symbol"
_ARGUMENTS = {"symbol": "fixture_add"}
_CALL_ID = "call_fixture_lookup"
_OUTPUT = "fixture_add is defined in scratch arithmetic.py"
_ANSWER = "SCRATCH_LOOKUP_OK"
_USER_PROMPT = "Find the harmless fixture_add symbol using the provided fixture lookup."
_PROVIDER_CALL = {
    "type": "function_call",
    "id": "fc_fixture",
    "call_id": _CALL_ID,
    "name": _TOOL,
    "arguments": json.dumps(_ARGUMENTS),
    "status": "completed",
}
_TOOL_SPEC = {
    "type": "function",
    "name": _TOOL,
    "description": "Look up a symbol in a fixture-only source table.",
    "inputSchema": {
        "type": "object",
        "properties": {"symbol": {"type": "string"}},
        "required": ["symbol"],
        "additionalProperties": False,
    },
}


def _response_events(index, first_item=_PROVIDER_CALL, *, answer=_ANSWER):
    response = {
        "id": f"resp_fixture_{index}",
        "object": "response",
        "created_at": 0,
        "model": _MODEL,
        "status": "in_progress",
        "output": [],
    }
    events = [{"type": "response.created", "response": response}]
    if index == 1:
        item = first_item
        events.extend(
            [
                {
                    "type": "response.output_item.added",
                    "output_index": 0,
                    "item": {**item, "arguments": "", "status": "in_progress"},
                },
                {
                    "type": "response.function_call_arguments.delta",
                    "item_id": item["id"],
                    "output_index": 0,
                    "delta": item["arguments"],
                },
                {
                    "type": "response.function_call_arguments.done",
                    "item_id": item["id"],
                    "output_index": 0,
                    "arguments": item["arguments"],
                    "name": item["name"],
                },
            ]
        )
    else:
        part = {
            "type": "output_text",
            "text": answer,
            "annotations": [],
            "logprobs": [],
        }
        item = {
            "type": "message",
            "id": "msg_fixture_tool_continuation",
            "role": "assistant",
            "status": "completed",
            "content": [part],
        }
        position = {"item_id": item["id"], "output_index": 0, "content_index": 0}
        events.extend(
            [
                {
                    "type": "response.output_item.added",
                    "output_index": 0,
                    "item": {**item, "status": "in_progress", "content": []},
                },
                {
                    "type": "response.content_part.added",
                    **position,
                    "part": {**part, "text": ""},
                },
                {
                    "type": "response.output_text.delta",
                    **position,
                    "delta": answer,
                    "logprobs": [],
                },
                {
                    "type": "response.output_text.done",
                    **position,
                    "text": answer,
                    "logprobs": [],
                },
                {"type": "response.content_part.done", **position, "part": part},
            ]
        )
    events.extend(
        [
            {"type": "response.output_item.done", "output_index": 0, "item": item},
            {
                "type": "response.completed",
                "response": {
                    **response,
                    "status": "completed",
                    "output": [item],
                    "usage": {
                        "input_tokens": 14,
                        "output_tokens": 6,
                        "total_tokens": 20,
                        "input_tokens_details": {"cached_tokens": 0},
                        "output_tokens_details": {"reasoning_tokens": 0},
                    },
                },
            },
        ]
    )
    return [
        {**event, "sequence_number": sequence} for sequence, event in enumerate(events)
    ]


class _FixtureProvider:
    def __init__(self):
        self.requests = []
        self.failures = []
        self.tool_call = None
        self.continuation: SingleToolContinuation | None = None

    async def responses(self, index):
        return _response_events(index)

    async def exchange(self, data):
        assert (
            data["model"] == _MODEL
            and data["stream"] is True
            and data["store"] is False
        )
        index = len(self.requests) + 1
        assert index in (1, 2)
        if index == 2:
            assert self.continuation is not None, (
                "Fixture received continuation before tool observation"
            )
            self.continuation.admit_request(data)
        self.requests.append(data)
        events = await self.responses(index)
        assert events[-1]["type"] == "response.completed"
        output = events[-1]["response"]["output"]
        if index == 1:
            assert len(output) == 1 and output[0]["type"] == "function_call"
            self.tool_call = output[0]
        else:
            assert len(output) == 1 and output[0]["type"] == "message"
        return events

    def observe_tool_call(self, *, thread, turn, frame):
        assert len(self.requests) == 1 and self.tool_call is not None
        self.continuation = SingleToolContinuation(
            self.requests[0],
            model=_MODEL,
            tool=_TOOL,
            thread_id=thread,
            turn_id=turn,
            provider_call=self.tool_call,
            native_call=frame,
        )

    async def serve(self, reader, writer):
        try:
            async with asyncio.timeout(5):
                # The only mounted endpoint admits the non-root launcher peer.
                peer = writer.get_extra_info("socket")
                _, uid, gid = struct.unpack(
                    "3i",
                    peer.getsockopt(
                        socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")
                    ),
                )
                assert (uid, gid) == (65532, 65532)
                request = await reader.readuntil(b"\r\n\r\n")
                first, *rest = request[:-4].split(b"\r\n")
                assert first == b"POST /v1/responses HTTP/1.1"
                headers = {
                    key.lower(): value
                    for key, value in (part.split(b":", 1) for part in rest)
                }
                length = int(headers[b"content-length"])
                assert 0 < length <= 1024 * 1024 and b"authorization" not in headers
                data = decode_object(await reader.readexactly(length))
                events = await self.exchange(data)
                body = b"".join(
                    b"data: " + json.dumps(event).encode() + b"\n\n" for event in events
                )
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\nContent-Length: "
                    + str(len(body)).encode()
                    + b"\r\n\r\n"
                    + body
                )
                await writer.drain()
        except Exception as failure:
            self.failures.append(failure)
        finally:
            writer.close()
            await writer.wait_closed()


@pytest.mark.asyncio
async def test_pinned_codex_dispatches_one_dynamic_symbol_lookup_and_continues():
    await exercise_pinned_codex_dynamic_fixture(_FixtureProvider())


async def exercise_pinned_codex_dynamic_fixture(fixture):
    image = os.environ.get("SAKURA_CODEX_DYNAMIC_FIXTURE_IMAGE", "")
    if not image or sys.platform != "linux" or os.geteuid() != 0:
        pytest.skip(
            "Set a pinned official fixture image on an isolated Linux Docker test host"
        )
    assert re.fullmatch(r"sha256:[a-f0-9]{64}", image)
    async with _native_process(image, fixture) as process:
        try:
            await _exercise_rpc(process, fixture)
        finally:
            if fixture.continuation is not None:
                fixture.continuation.revoke()


@asynccontextmanager
async def _native_process(image, fixture, *, workspace: Path | None = None):
    container = f"s745-native-rpc-{uuid4().hex[:12]}"
    with tempfile.TemporaryDirectory(prefix="s745-dynamic-", dir="/tmp") as path:
        directory = Path(path) / "provider"
        directory.mkdir()
        os.chown(directory, 0, 65532)
        directory.chmod(0o710)
        endpoint = directory / "responses.sock"
        server = await asyncio.start_unix_server(
            fixture.serve, path=endpoint, limit=8192
        )
        os.chown(endpoint, 0, 65532)
        endpoint.chmod(0o660)
        workspace_mount = (
            (
                "--mount",
                f"type=bind,src={workspace},dst=/workspace,bind-recursive=disabled,bind-propagation=rprivate",
            )
            if workspace is not None
            else ()
        )
        async with server:
            process = await asyncio.create_subprocess_exec(
                "docker",
                "run",
                "--rm",
                "--pull=never",
                "-i",
                "--name",
                container,
                "--network",
                "none",
                "--read-only",
                "--user",
                "65532:65532",
                "--cap-drop",
                "ALL",
                "--security-opt",
                "no-new-privileges:true",
                "--no-healthcheck",
                "--log-driver=none",
                "--memory=768m",
                "--memory-swap=768m",
                "--cpus=2",
                "--pids-limit=128",
                "--ipc",
                "private",
                "--workdir",
                "/workspace",
                "--tmpfs",
                "/home/agent:rw,noexec,nosuid,nodev,uid=65532,gid=65532,mode=0700,size=32m",
                "--tmpfs",
                "/tmp:rw,noexec,nosuid,nodev,uid=65532,gid=65532,mode=0700,size=16m",
                "--mount",
                f"type=bind,src={directory},dst=/run/sakura-provider,readonly,bind-recursive=disabled,bind-propagation=rprivate",
                *workspace_mount,
                "--env",
                "SAKURA_PROVIDER_READ_IDLE_MS=10000",
                "--entrypoint",
                "/usr/local/bin/sakura-provider-launcher",
                image,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                limit=256 * 1024,
            )
            try:
                yield process
            finally:
                process.stdin.close()
                try:
                    await asyncio.wait_for(process.wait(), 5)
                except TimeoutError:
                    cleanup = await asyncio.create_subprocess_exec(
                        "docker",
                        "rm",
                        "-f",
                        container,
                        stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.DEVNULL,
                    )
                    await asyncio.wait_for(cleanup.wait(), 10)
                    await asyncio.wait_for(process.wait(), 5)
                    raise AssertionError(
                        "Native fixture did not stop when its input closed"
                    ) from None


async def _exercise_rpc(process, fixture):
    async def send(frame):
        process.stdin.write(json.dumps(frame).encode() + b"\n")
        await process.stdin.drain()

    async def read():
        frame = await process.stdout.readline()
        assert frame, "Native App Server ended before the fixture completed"
        return decode_object(frame)

    async def result(request_id, method, params, *, early=None):
        await send({"id": request_id, "method": method, "params": params})
        while True:
            frame = await read()
            if frame.get("id") == request_id and "method" not in frame:
                assert "result" in frame, f"Native App Server rejected {method}"
                return frame["result"]
            if early is None:
                assert "id" not in frame, (
                    "Unexpected server request before native acknowledgement"
                )
            else:
                assert len(early) < 32, "Too many events before turn acknowledgement"
                early.append(frame)

    async with asyncio.timeout(30):
        initialized = await result(
            1,
            "initialize",
            {
                "clientInfo": {"name": "sakura_fixture", "version": "0.1"},
                "capabilities": {"experimentalApi": True},
            },
        )
        assert re.search(r"(?<![0-9])0\.170\.0(?![0-9])", initialized["userAgent"])
        await send({"method": "initialized", "params": {}})
        opened = await result(
            2,
            "thread/start",
            {
                "cwd": "/workspace",
                "sandbox": "read-only",
                "approvalPolicy": "never",
                "model": _MODEL,
                "ephemeral": True,
                "dynamicTools": [_TOOL_SPEC],
            },
        )
        thread = opened["thread"]["id"]
        assert opened["thread"]["ephemeral"] is True
        early = []
        started = await result(
            3,
            "turn/start",
            {
                "threadId": thread,
                "input": [{"type": "text", "text": _USER_PROMPT}],
                "approvalPolicy": "never",
                "sandboxPolicy": {"type": "readOnly", "networkAccess": False},
            },
            early=early,
        )
        turn = started["turn"]["id"]
        item_events = []
        messages = []
        received_calls = 0
        buffered = iter(early)
        while True:
            frame = next(buffered, None)
            if frame is None:
                frame = await read()
            method = frame.get("method")
            params = frame.get("params", {})
            if "id" in frame:
                assert method == "item/tool/call" and received_calls == 0
                fixture.observe_tool_call(thread=thread, turn=turn, frame=frame)
                received_calls += 1
                # A fixed fixture table returns one approved symbol. No shell,
                # filesystem path, repository access or credentials are available.
                reply = {
                    "id": frame["id"],
                    "result": {
                        "success": True,
                        "contentItems": [{"type": "inputText", "text": _OUTPUT}],
                    },
                }
                fixture.continuation.admit_reply(reply)
                await send(reply)
            elif (
                method in ("item/started", "item/completed")
                and params.get("item", {}).get("type") == "dynamicToolCall"
            ):
                assert params["threadId"] == thread and params["turnId"] == turn
                item = params["item"]
                assert item["id"] == _CALL_ID and item["tool"] == _TOOL
                item_events.append((method, item["status"]))
            elif method == "item/agentMessage/delta":
                messages.append(params["delta"])
            elif method == "turn/completed":
                assert params["threadId"] == thread and params["turn"]["id"] == turn
                assert params["turn"]["status"] == "completed"
                break
        assert received_calls == 1 and "".join(messages) == _ANSWER
        assert item_events == [
            ("item/started", "inProgress"),
            ("item/completed", "completed"),
        ]
        assert not fixture.failures and len(fixture.requests) == 2
