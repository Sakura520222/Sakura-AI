"""Claude initialization is a bounded, cleanup-fenced control exchange."""

import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import asdict
from uuid import uuid4

import httpx
import pytest
from sakura_ai_sandboxer.app import create_app
from sakura_ai_sandboxer.claude_enrollment import (
    CLAUDE_BACKEND,
    CLAUDE_CLI_VERSION,
    CLAUDE_ENROLLMENT_SCHEMA,
    CLAUDE_INIT_ID,
    CLAUDE_SDK_VERSION,
    _claude_fields,
)
from sakura_ai_sandboxer.managed_protocol import CLAUDE_BACKEND_ARGV

from backend.services.claude_code_contract import ClaudeCodeError
from backend.services.claude_sandbox_transport import probe_claude_code
from sandboxer.tests.test_managed_sessions import FakeBackend, admission, line
from sandboxer.tests.test_managed_sessions import workspace as _workspace
from sandboxer.tests.test_opencode_managed_session import _Runner

workspace = _workspace
_IMAGE = "sha256:" + "c" * 64
_START = {**admission(), "backend": CLAUDE_BACKEND}
_ENDPOINT = "/v1/runtime-sessions"
_INIT = {
    "type": "control_request",
    "request_id": CLAUDE_INIT_ID,
    "request": {"subtype": "initialize", "hooks": None},
}
_NOTICE = {
    "type": "system",
    "subtype": "ui_invalidate",
    "event": "fixture",
    "session_id": "private-session",
    "uuid": "fixture-uuid",
}
_PERMISSION_REQUEST = {
    "type": "control_request",
    "request_id": "req_native_permission",
    "request": {
        "subtype": "can_use_tool",
        "tool_name": "Read",
        "tool_use_id": "toolu_fixture",
        "input": {"file_path": "fixture.md"},
        "permission_suggestions": None,
        "blocked_path": None,
    },
}
_PERMISSION_ALLOW = {
    "type": "control_response",
    "response": {
        "subtype": "success",
        "request_id": _PERMISSION_REQUEST["request_id"],
        "response": {"behavior": "allow", "updatedInput": {"file_path": "fixture.md"}},
    },
}


def _reply(*, version=CLAUDE_CLI_VERSION, mode="dontAsk", permission=None):
    return {
        "type": "control_response",
        "response": {
            "subtype": "success",
            "request_id": CLAUDE_INIT_ID,
            "pending_permission_requests": permission,
            "response": {
                "claude_code_version": version,
                "current_permission_mode": mode,
                "opaque": "private-peer-value",
            },
        },
    }


@asynccontextmanager
async def _fixture(config, *, image=_IMAGE):
    runtime = FakeBackend()
    runtime.claude_image_reference = image
    app = create_app(config, runtime=runtime)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://fixture"
    ) as client:
        try:
            yield runtime, client
        finally:
            await app.state.managed_backend_sessions.shutdown()


@pytest.mark.asyncio
async def test_app_probe_only_sends_control_initialization_and_confirms_cleanup(
    workspace,
):
    _, config = workspace
    async with _fixture(config) as (runtime, client):
        runtime.runtime_channel.outputs.put_nowait(line(_NOTICE))
        runtime.runtime_channel.outputs.put_nowait(line(_reply()))
        result = await probe_claude_code(
            _Runner(client),
            isolation_id=uuid4(),
            image_digest=_IMAGE,
            read_idle_seconds=2,
        )
        assert asdict(result) == {
            "backend": CLAUDE_BACKEND,
            "sdk_version": CLAUDE_SDK_VERSION,
            "cli_version": CLAUDE_CLI_VERSION,
            "model_available": False,
            "write_tools_available": False,
        }
        (launch,) = runtime.launches
        assert launch.image_digest == _IMAGE and launch.argv == CLAUDE_BACKEND_ARGV
        assert (
            launch.read_only
            and launch.network_mode == "none"
            and launch.provider_binding is None
        )
        assert runtime.runtime_channel.sent.get_nowait() == line(_INIT)
        assert runtime.runtime_channel.sent.empty()
        assert runtime.managed_cancelled == [launch.request_id]


@pytest.mark.asyncio
async def test_daemon_rejects_user_model_permission_and_extra_init_frames(workspace):
    _, config = workspace
    async with _fixture(config, image=None) as (runtime, client):
        assert (await client.post(_ENDPOINT, json=_START)).status_code == 503
        assert not runtime.launches
    async with _fixture(config) as (runtime, client):
        opened = await client.post(_ENDPOINT, json=_START)
        assert opened.status_code == 201
        data = opened.json()["data"]
        scope = f"{_ENDPOINT}/{data['request_id']}"
        headers = {"x-sakura-session-token": data["session_token"]}
        for frame in (
            {"type": "user", "message": {"role": "user", "content": "fixture"}},
            {**_INIT, "request": {"subtype": "set_model", "model": "fixture"}},
            *(
                {**_INIT, "request": {"subtype": "set_permission_mode", "mode": mode}}
                for mode in ("default", "acceptEdits", "auto", "bypassPermissions")
            ),
            _PERMISSION_ALLOW,
            {
                **_INIT,
                "request": {"subtype": "initialize", "hooks": [], "mcpServers": {}},
            },
        ):
            result = await client.post(
                f"{scope}/stdin/0", content=line(frame), headers=headers
            )
            assert result.status_code == 403
        assert runtime.runtime_channel.sent.empty()
        assert (
            await client.post(f"{scope}/stdin/0", content=line(_INIT), headers=headers)
        ).status_code == 200
        assert (
            await client.post(f"{scope}/stdin/1", content=line(_INIT), headers=headers)
        ).status_code == 403
        assert (
            await client.post(
                f"{scope}/stdin/1", content=line(_PERMISSION_ALLOW), headers=headers
            )
        ).status_code == 403
        assert runtime.runtime_channel.sent.get_nowait() == line(_INIT)
        assert runtime.runtime_channel.sent.empty()
        runtime.runtime_channel.outputs.put_nowait(line(_reply()))
        accepted = await client.get(f"{scope}/stdout/0", headers=headers)
        assert accepted.status_code == 200 and "private-peer-value" not in accepted.text
        assert (
            await client.get(f"{scope}/stdout/1", headers=headers)
        ).status_code == 409
        assert (await client.post(f"{scope}/cancel", headers=headers)).json()[
            "data"
        ] == {"closed": True}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "frames",
    [
        [_reply(version="0.0.0")],
        [_reply(mode="default")],
        [_reply(mode="acceptEdits")],
        [_reply(mode="auto")],
        [_reply(mode="bypassPermissions")],
        [_reply(permission=[{"tool": "fixture"}])],
        [_PERMISSION_REQUEST],
        [_NOTICE, _NOTICE],
    ],
)
async def test_unexpected_peer_frames_fail_and_close_without_leaking_the_frame(
    workspace, frames
):
    _, config = workspace
    async with _fixture(config) as (runtime, client):
        for frame in frames:
            runtime.runtime_channel.outputs.put_nowait(line(frame))
        with pytest.raises(
            ClaudeCodeError, match="^claude_initialization_unavailable$"
        ):
            await probe_claude_code(
                _Runner(client),
                isolation_id=uuid4(),
                image_digest=_IMAGE,
                read_idle_seconds=2,
            )
        assert runtime.managed_cancelled == [runtime.launches[0].request_id]


@pytest.mark.asyncio
async def test_cancel_during_admission_drains_authorized_session(workspace):
    _, config = workspace
    async with _fixture(config) as (runtime, client):
        release = asyncio.Event()
        cancel = asyncio.Event()
        runner = _Runner(client, gate=release)
        execution = asyncio.create_task(
            probe_claude_code(
                runner,
                isolation_id=uuid4(),
                image_digest=_IMAGE,
                read_idle_seconds=2,
                cancel_event=cancel,
            )
        )
        try:
            await asyncio.wait_for(runner.admitted.wait(), 5)
            cancel.set()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await execution
            assert runtime.managed_cancelled == [runtime.launches[0].request_id]
        finally:
            release.set()
            await asyncio.gather(execution, return_exceptions=True)


@pytest.mark.asyncio
async def test_idle_initialization_closes_the_running_peer(workspace):
    _, config = workspace
    async with _fixture(config) as (runtime, client):
        with pytest.raises(ClaudeCodeError, match="^claude_initialization_idle$"):
            await probe_claude_code(
                _Runner(client),
                isolation_id=uuid4(),
                image_digest=_IMAGE,
                read_idle_seconds=0.05,
            )
        assert runtime.managed_cancelled == [runtime.launches[0].request_id]


def test_protected_manifest_has_no_provider_or_model_configuration():
    fields = {
        "schema": CLAUDE_ENROLLMENT_SCHEMA,
        "release": CLAUDE_SDK_VERSION,
        "image_digest": _IMAGE,
        "app_uid": 1000,
        "app_gid": 1000,
        "daemon_uid": 0,
        "daemon_gid": 0,
        "socket_group": 9473,
    }
    assert _claude_fields(json.dumps(fields).encode()) == fields
    for update in (
        {"model_id": "fixture"},
        {"provider": "fixture"},
        {"app_uid": 65532},
        {"image_digest": "latest"},
    ):
        with pytest.raises(ValueError):
            _claude_fields(json.dumps(fields | update).encode())
