"""Portable framing tests plus Linux-only native peer/file checks."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import sys

import pytest
from sakura_ai_sandboxer.codex_approvals import CodexApprovalMode
from sakura_ai_sandboxer.codex_tool_policy import ToolWireRejected
from sakura_ai_sandboxer.codex_workspace_wire import workspace_model_catalog
from sakura_ai_sandboxer.errors import (
    InvalidRequestError,
    RequestConflictError,
    RuntimeUnavailableError,
)
from sakura_ai_sandboxer.provider_socket import (
    OPENCODE_PROFILE_NAME,
    PROVIDER_READ_PROGRESS_FRAME,
    ProviderSocket,
    ProviderSocketBinding,
)

_RUNTIME_ID = "managed-" + "a" * 32
_MODEL = "test-model"
_BODY = {"model": _MODEL, "input": "fixture", "stream": True, "store": False}
_NATIVE = sys.platform == "linux" and getattr(os, "geteuid", lambda: -1)() == 0


def request_bytes(
    body=None,
    *,
    target=b"/v1/responses",
    extra=b"",
):
    payload = json.dumps(_BODY if body is None else body).encode()
    return (
        b"POST " + target + b" HTTP/1.1\r\nHost: localhost\r\n"
        b"Content-Type: application/json\r\nContent-Length: "
        + str(len(payload)).encode()
        + b"\r\n"
        + extra
        + b"\r\n"
        + payload
    )


async def events(_body):
    yield b'data: {"type":"response.created"}\n\n'
    yield b'data: {"type":"response.completed"}\n\n'


def relay_for(directory, *, idle=1.0, limit=1024):
    binding = ProviderSocketBinding(_RUNTIME_ID, _MODEL, events, idle)
    return ProviderSocket(
        directory,
        binding,
        uid=65532,
        gid=65532,
        read_idle=idle,
        max_response_bytes=limit,
    )


async def reader_for(payload):
    reader = asyncio.StreamReader()
    reader.feed_data(payload)
    reader.feed_eof()
    return reader


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        request_bytes(target=b"http://elsewhere.invalid/v1/responses"),
        request_bytes(target=b"/v1/responses?x=y"),
        request_bytes(target=b"/v1/models"),
        request_bytes(extra=b"Transfer-Encoding: chunked\r\n"),
        request_bytes(extra=b"Authorization: Bearer fake\r\n"),
        request_bytes(extra=b"X-Forwarded-Host: fake\r\n"),
        request_bytes(extra=b"Content-Length: 1\r\n"),
        request_bytes(extra=b"Host: localhost\r\n"),
        request_bytes(extra=b"User-Agent: " + b"x" * 9000 + b"\r\n"),
        request_bytes(body={**_BODY, "model": "other"}),
        request_bytes(body={**_BODY, "url": "https://elsewhere.invalid"}),
        request_bytes(
            body={**_BODY, "input": [{"file_url": "https://elsewhere.invalid"}]}
        ),
        request_bytes(body={**_BODY, "store": True}),
        request_bytes(body={**_BODY, "stream": False}),
        request_bytes() + request_bytes(),
        request_bytes()[:-2],
    ],
)
async def test_provider_only_accepts_one_bounded_fixed_endpoint_and_text_body(
    tmp_path, payload
):
    relay = relay_for(tmp_path)
    with pytest.raises(InvalidRequestError):
        await relay._read_request(await reader_for(payload))
    assert await relay._read_request(await reader_for(request_bytes())) == _BODY


@pytest.mark.asyncio
async def test_opencode_profile_selects_only_chat_completions_wire(tmp_path):
    binding = ProviderSocketBinding(
        _RUNTIME_ID,
        "selected",
        events,
        1.0,
        opencode_profile=b'{"model":"sakura/selected"}',
    )
    relay = ProviderSocket(
        tmp_path, binding, uid=65532, gid=65532, read_idle=1.0, max_response_bytes=1024
    )
    payload = {"model": "selected", "stream": True, "messages": [], "max_tokens": 64}
    with pytest.raises(InvalidRequestError):
        await relay._read_request(await reader_for(request_bytes(payload)))
    request = request_bytes(payload, target=b"/v1/chat/completions")
    assert await relay._read_request(await reader_for(request)) == payload
    with pytest.raises(InvalidRequestError):
        await relay_for(tmp_path)._read_request(await reader_for(request))


@pytest.mark.asyncio
@pytest.mark.skipif(not _NATIVE, reason="Linux root SO_PEERCRED and chown are required")
async def test_opencode_profile_mode_is_verified_and_cleaned_with_socket(tmp_path):
    configuration = b'{"model":"sakura/selected"}'
    binding = ProviderSocketBinding(
        _RUNTIME_ID, "selected", events, 1.0, opencode_profile=configuration
    )
    relay = await ProviderSocket.open(
        tmp_path,
        binding,
        uid=65532,
        gid=65532,
        read_idle=1.0,
        max_response_bytes=1024,
    )
    profile = relay.directory / OPENCODE_PROFILE_NAME
    try:
        data = profile.stat()
        assert (data.st_uid, data.st_gid, stat.S_IMODE(data.st_mode)) == (
            0,
            65532,
            0o440,
        )
        assert profile.read_bytes() == configuration
        relay.verify()
        profile.chmod(0o640)
        with pytest.raises(RuntimeUnavailableError, match="profile identity changed"):
            relay.verify()
    finally:
        await relay.close(asyncio.get_running_loop().time() + 2)
    assert not profile.exists() and not relay.directory.exists()


@pytest.mark.asyncio
@pytest.mark.skipif(not _NATIVE, reason="Linux root SO_PEERCRED and chown are required")
async def test_codex_workspace_catalog_is_in_the_private_socket_mount(tmp_path):
    catalog = workspace_model_catalog(_MODEL, 32_768)
    with pytest.raises(InvalidRequestError, match="invalid workspace catalog binding"):
        ProviderSocketBinding(
            _RUNTIME_ID, _MODEL, events, 1.0, codex_workspace_catalog=catalog
        )
    binding = ProviderSocketBinding(
        _RUNTIME_ID,
        _MODEL,
        events,
        1.0,
        workspace_mode=CodexApprovalMode.BYPASS,
        codex_workspace_catalog=catalog,
    )
    relay = await ProviderSocket.open(
        tmp_path, binding, uid=65532, gid=65532, read_idle=1.0, max_response_bytes=1024
    )
    try:
        config = relay.codex_startup_config
        assert config.parent == relay.directory
        assert (
            config.read_text()
            == 'model_catalog_json = "/run/sakura-provider/codex-models.json"\n'
        )
        catalog_path = relay.directory / "codex-models.json"
        (model,) = json.loads(catalog_path.read_bytes())["models"]
        assert model["slug"] == _MODEL and model["context_window"] == 32_768
        assert model["apply_patch_tool_type"] == "freeform"
        assert model["shell_type"] == "disabled"
        catalog_path.chmod(0o640)
        with pytest.raises(RuntimeUnavailableError, match="profile identity changed"):
            relay.verify()
    finally:
        await relay.close(asyncio.get_running_loop().time() + 2)
    assert not relay.directory.exists()


@pytest.mark.asyncio
async def test_header_and_body_fragments_reset_inactivity_without_total_deadline(
    tmp_path,
):
    relay = relay_for(tmp_path, idle=0.15)
    reader = asyncio.StreamReader()
    payload = request_bytes()
    chunks = [payload[:12], payload[12:35], payload[35:80], payload[80:]]

    async def write_fragments():
        for chunk in chunks:
            await asyncio.sleep(0.06)
            reader.feed_data(chunk)
        reader.feed_eof()

    producer = asyncio.create_task(write_fragments())
    assert await relay._read_request(reader) == _BODY
    await producer


@pytest.mark.asyncio
async def test_read_idle_expires_for_a_silent_peer(tmp_path):
    relay = relay_for(tmp_path, idle=0.02)
    with pytest.raises(TimeoutError):
        await relay._read_request(asyncio.StreamReader())


@pytest.mark.asyncio
@pytest.mark.skipif(not _NATIVE, reason="Linux root SO_PEERCRED and chown are required")
async def test_socket_peer_permissions_single_call_and_revoke(tmp_path):
    calls = []

    async def observed(body):
        calls.append(body)
        async for event in events(body):
            yield event

    binding = ProviderSocketBinding(_RUNTIME_ID, _MODEL, observed, 1)
    wrong_peer = await ProviderSocket.open(
        tmp_path,
        binding,
        uid=65532,
        gid=65532,
        read_idle=1,
        max_response_bytes=4096,
    )
    limit = asyncio.get_running_loop().time() + 2
    root_reader, root_writer = await asyncio.open_unix_connection(wrong_peer.path)
    try:
        assert await root_reader.read() == b""
        assert not calls
    finally:
        root_writer.close()
        await wrong_peer.close(limit)

    relay = await ProviderSocket.open(
        tmp_path,
        binding,
        uid=0,
        gid=0,
        read_idle=1,
        max_response_bytes=4096,
    )
    assert stat.S_IMODE(relay.directory.lstat().st_mode) == 0o710
    assert stat.S_IMODE(relay.path.lstat().st_mode) == 0o660
    relay.verify()

    async def post():
        reader, writer = await asyncio.open_unix_connection(relay.path)
        try:
            writer.write(request_bytes())
            await writer.drain()
            return await asyncio.wait_for(reader.read(), timeout=1)
        finally:
            writer.close()
            await writer.wait_closed()

    try:
        response = await post()
        assert response.startswith(b"HTTP/1.1 200")
        assert b"response.created" in response and b"response.completed" in response
        assert response.endswith(b"0\r\n\r\n")
        assert (await post()).startswith(b"HTTP/1.1 409")
        assert calls == [_BODY]
    finally:
        await relay.close(asyncio.get_running_loop().time() + 2)
    assert not relay.directory.exists()
    with pytest.raises(OSError):
        await asyncio.open_unix_connection(relay.path)


@pytest.mark.asyncio
@pytest.mark.skipif(not _NATIVE, reason="Linux root SO_PEERCRED and chown are required")
async def test_socket_revocation_cancels_activity_and_socket_modes_are_pinned(tmp_path):
    active = asyncio.Event()
    cancelled = asyncio.Event()

    async def idle(_):
        active.set()
        try:
            yield b'data: {"type":"response.created"}\n\n'
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    binding = ProviderSocketBinding(_RUNTIME_ID, _MODEL, idle, 10)
    relay = await ProviderSocket.open(
        tmp_path,
        binding,
        uid=0,
        gid=0,
        read_idle=10,
        max_response_bytes=4096,
    )
    relay.path.chmod(0o666)
    with pytest.raises(RuntimeUnavailableError, match="identity changed"):
        relay.verify()
    relay.path.chmod(0o660)
    reader, writer = await asyncio.open_unix_connection(relay.path)
    try:
        writer.write(request_bytes())
        await writer.drain()
        await asyncio.wait_for(active.wait(), 1)
        assert b"200" in await reader.readline()
        await relay.close(asyncio.get_running_loop().time() + 2)
        assert cancelled.is_set() and not relay.directory.exists()
    finally:
        writer.close()
        await writer.wait_closed()


@pytest.mark.asyncio
@pytest.mark.skipif(not _NATIVE, reason="Linux root SO_PEERCRED and chown are required")
async def test_insecure_socket_root_is_denied_before_listener_creation(tmp_path):
    tmp_path.chmod(0o777)
    with pytest.raises(RuntimeUnavailableError, match="unsafe"):
        await ProviderSocket.open(
            tmp_path,
            ProviderSocketBinding(_RUNTIME_ID, _MODEL, events, 1),
            uid=0,
            gid=0,
            read_idle=1,
            max_response_bytes=4096,
        )
    assert not (tmp_path / "provider").exists()


class _ResponseWriter:
    def __init__(self):
        self.writes = []

    def write(self, payload):
        self.writes.append(payload)

    async def drain(self):
        pass

    def close(self):
        pass


@pytest.mark.asyncio
async def test_unadmitted_tool_wire_returns_a_fixed_http_error(tmp_path):
    async def reject(body):
        if body.get("input"):
            raise ToolWireRejected("managed tool continuation does not match")
        yield b"data: {}\n\n"

    relay = ProviderSocket(
        tmp_path,
        ProviderSocketBinding(_RUNTIME_ID, _MODEL, reject, 1, read_tool=True),
        uid=65532,
        gid=65532,
        read_idle=1,
        max_response_bytes=4096,
    )
    writer = _ResponseWriter()
    await relay._send_stream(_BODY, writer)
    assert writer.writes == [
        b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
    ]


@pytest.mark.asyncio
async def test_tool_socket_rejected_reconnect_does_not_spend_continuation_slot(
    tmp_path, monkeypatch
):
    opened = asyncio.Event()
    finish_first = asyncio.Event()
    admitted = []

    async def open_metered_stream(body):
        leg = body["input"]
        if leg == "fixture" and not admitted:
            admitted.append(leg)
            opened.set()
            await finish_first.wait()
        elif (
            leg == "fixture result"
            and admitted == ["fixture"]
            and finish_first.is_set()
        ):
            admitted.append(leg)
        else:
            raise RequestConflictError("Provider leg is already used or unavailable")
        async for event in events(body):
            yield event

    relay = ProviderSocket(
        tmp_path,
        ProviderSocketBinding(
            _RUNTIME_ID, _MODEL, open_metered_stream, 1, read_tool=True
        ),
        uid=65532,
        gid=65532,
        read_idle=1,
        max_response_bytes=4096,
    )
    monkeypatch.setattr(relay, "verify", lambda: None)

    async def post(body):
        reader = asyncio.StreamReader()
        reader.feed_data(request_bytes(body))
        writer = _ResponseWriter()
        await relay._serve(reader, writer)
        return b"".join(writer.writes)

    async with asyncio.TaskGroup() as group:
        initial = group.create_task(post(_BODY))
        await asyncio.wait_for(opened.wait(), 1)
        assert (await post(_BODY)).startswith(b"HTTP/1.1 409")
        finish_first.set()
        assert (await initial).startswith(b"HTTP/1.1 200")

    continuation = {**_BODY, "input": "fixture result"}
    assert (await post(continuation)).startswith(b"HTTP/1.1 200")
    assert (await post(continuation)).startswith(b"HTTP/1.1 409")
    assert admitted == ["fixture", "fixture result"]


@pytest.mark.asyncio
@pytest.mark.parametrize("overflow", [False, True])
async def test_sse_relay_has_byte_bounds_and_refreshes_read_idle(
    tmp_path, monkeypatch, overflow
):
    relay = relay_for(tmp_path, idle=0.15, limit=1024)
    monkeypatch.setattr(relay, "verify", lambda: None)
    writer = _ResponseWriter()
    created = b'data: {"type":"response.created"}\n\n'
    complete = b'data: {"type":"response.completed"}\n\n'

    async def sleepy_stream(body):
        for data in (PROVIDER_READ_PROGRESS_FRAME, created, created, complete):
            await asyncio.sleep(0.06)
            yield b"data: " + b"x" * 2000 + b"\n\n" if overflow else data

    relay._binding = ProviderSocketBinding(_RUNTIME_ID, _MODEL, sleepy_stream, 0.15)
    await relay._send_stream(_BODY, writer)
    if overflow:
        assert not writer.writes
    else:
        assert writer.writes[0].startswith(b"HTTP/1.1 200")
        assert any(PROVIDER_READ_PROGRESS_FRAME in chunk for chunk in writer.writes)
        assert complete in writer.writes[-2]
        assert writer.writes[-1] == b"0\r\n\r\n"


@pytest.mark.asyncio
async def test_provider_accepts_structured_text_without_tool_or_attachment_access(
    tmp_path,
):
    relay = relay_for(tmp_path)
    payload = {
        **_BODY,
        "instructions": "Fixture guidance",
        "tools": [],
        "input": [
            {"type": "message", "role": "developer", "content": "Review the fixture."},
            {"role": "user", "content": [{"type": "input_text", "text": "Continue."}]},
            {
                "role": "assistant",
                "content": [{"type": "output_text", "text": "Done."}],
            },
        ],
    }
    assert (
        await relay._read_request(await reader_for(request_bytes(payload))) == payload
    )
    for disallowed in (
        {**payload, "tools": [{"type": "web_search"}]},
        {**payload, "previous_response_id": "other-turn"},
        {
            **payload,
            "input": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "input_image",
                            "image_url": "https://elsewhere.invalid/image",
                        },
                    ],
                }
            ],
        },
        {**payload, "input": [{"role": "tool", "content": "untrusted result"}]},
    ):
        with pytest.raises(InvalidRequestError):
            await relay._read_request(await reader_for(request_bytes(disallowed)))


_NATIVE_REQUEST = {
    **_BODY,
    "input": [
        {
            "type": "message",
            "role": "user",
            "id": None,
            "content": [{"type": "input_text", "text": "fixture"}],
        }
    ],
    "tools": [
        {
            "type": "function",
            "name": "exec_command",
            "description": "fixture declaration",
            "parameters": {"type": "object"},
            "strict": False,
        }
    ],
    "client_metadata": {"thread_id": "fixture"},
    "include": ["reasoning.encrypted_content"],
    "parallel_tool_calls": True,
    "prompt_cache_key": "fixture",
    "reasoning": {"effort": "medium"},
    "text": {"verbosity": "medium"},
    "tool_choice": "auto",
}


@pytest.mark.asyncio
async def test_observed_native_envelope_projects_only_text_and_discards_tool_offers(
    tmp_path,
):
    relay = relay_for(tmp_path)
    result = await relay._read_request(
        await reader_for(request_bytes(body=_NATIVE_REQUEST))
    )
    assert result == {
        "model": _MODEL,
        "stream": True,
        "store": False,
        "tools": [],
        "input": [
            {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "fixture"}],
            }
        ],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "override",
    [
        {"tool_choice": "required"},
        {
            "tools": [
                {
                    "type": "function",
                    "name": "sakura_fixture_lookup_symbol",
                    "description": "Fixture lookup",
                    "parameters": {"type": "object"},
                    "strict": False,
                }
            ]
        },
        {"tools": [{"type": "mcp", "url": "https://fixture.invalid"}]},
        {"url": "https://fixture.invalid"},
        {
            "input": [
                {
                    "type": "function_call_output",
                    "call_id": "fixture",
                    "output": "fixture",
                }
            ]
        },
        {
            "input": [
                {
                    "type": "message",
                    "role": "user",
                    "content": [
                        {"type": "input_image", "image_url": "https://fixture.invalid"}
                    ],
                }
            ]
        },
        {"text": {"format": {"type": "json_schema", "schema": {}}}},
    ],
)
async def test_native_projection_refuses_tools_attachments_and_other_extensions(
    tmp_path, override
):
    relay = relay_for(tmp_path)
    with pytest.raises(InvalidRequestError):
        await relay._read_request(
            await reader_for(request_bytes(body={**_NATIVE_REQUEST, **override}))
        )


_FALLBACK_NAMESPACE = {
    "type": "namespace",
    "name": "multi_agent_v1",
    "description": "Pinned fallback fixture declarations",
    "tools": [
        {
            "type": "function",
            "name": label,
            "description": "fixture declaration",
            "parameters": {"type": "object"},
            "strict": False,
        }
        for label in (
            "close_agent",
            "resume_agent",
            "send_input",
            "spawn_agent",
            "wait_agent",
        )
    ],
}


@pytest.mark.asyncio
async def test_pinned_unlisted_model_namespace_is_discarded_before_egress(tmp_path):
    relay = relay_for(tmp_path)
    raw = {**_NATIVE_REQUEST, "tools": [*_NATIVE_REQUEST["tools"], _FALLBACK_NAMESPACE]}
    projected = await relay._read_request(await reader_for(request_bytes(body=raw)))
    assert projected["tools"] == []
    assert not any(key in projected for key in ("parallel_tool_calls", "tool_choice"))
    assert "multi_agent_v1" not in json.dumps(projected)


@pytest.mark.parametrize(
    "change",
    [
        {"name": "remote_fixture"},
        {"tools": _FALLBACK_NAMESPACE["tools"][:1]},
        {
            "tools": [
                *_FALLBACK_NAMESPACE["tools"][:-1],
                _FALLBACK_NAMESPACE["tools"][0],
            ]
        },
        {
            "tools": [
                *_FALLBACK_NAMESPACE["tools"][:-1],
                {**_FALLBACK_NAMESPACE["tools"][-1], "arguments": {}},
            ]
        },
        {
            "tools": [
                *_FALLBACK_NAMESPACE["tools"][:-1],
                {**_FALLBACK_NAMESPACE["tools"][-1], "name": "remote_operation"},
            ]
        },
    ],
)
@pytest.mark.asyncio
async def test_unrecognized_namespace_and_invocation_fields_are_denied(
    tmp_path, change
):
    relay = relay_for(tmp_path)
    raw = {**_NATIVE_REQUEST, "tools": [{**_FALLBACK_NAMESPACE, **change}]}
    with pytest.raises(InvalidRequestError):
        await relay._read_request(await reader_for(request_bytes(body=raw)))
