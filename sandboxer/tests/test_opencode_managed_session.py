"""The initialization-only profile reuses the managed UDS session contract."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import asdict
from uuid import uuid4

import httpx
import pytest
from sakura_ai_sandboxer.app import create_app
from sakura_ai_sandboxer.errors import InvalidRequestError, PolicyDeniedError
from sakura_ai_sandboxer.managed_protocol import (
    MAX_LINE_BYTES,
    OPENCODE_BACKEND_ARGV,
    MeteredOpenCodeFrames,
)

from backend.services.opencode_acp_contract import (
    OpenCodeError,
    OpenCodeLaunch,
    probe_opencode,
)
from backend.services.opencode_sandbox_transport import SandboxOpenCodeTransport
from sandboxer.tests.test_managed_sessions import FakeBackend, admission, line
from sandboxer.tests.test_managed_sessions import workspace as _workspace

workspace = _workspace

_API = "/v1/runtime-sessions"
_IMAGE = "sha256:" + "d" * 64
_START = {**admission(), "backend": "opencode_acp"}
_INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": 1,
        "clientCapabilities": {
            "fs": {"readTextFile": False, "writeTextFile": False},
            "terminal": False,
        },
    },
}
_REPLY = {
    "jsonrpc": "2.0",
    "id": 1,
    "result": {
        "protocolVersion": 1,
        "agentInfo": {"name": "OpenCode", "version": "1.19.6"},
        "agentCapabilities": {"loadSession": True, "other": "unexposed"},
    },
}


def test_metered_wire_allows_one_scoped_prompt_and_history_read():
    wire = MeteredOpenCodeFrames()
    session = "ses_owned_fixture"

    def send(ident, method, params, sequence):
        wire.admit_input(
            line({"jsonrpc": "2.0", "id": ident, "method": method, "params": params}),
            MAX_LINE_BYTES,
            sequence,
        )

    def receive(data):
        return wire.admit_output(data, line(data))

    filesystem = {"cwd": "/workspace", "mcpServers": []}
    wire.admit_input(line(_INITIALIZE), MAX_LINE_BYTES, 0)
    with pytest.raises(PolicyDeniedError):
        send(2, "session/new", filesystem, 1)
    assert '"loadSession": true' in receive(_REPLY)
    with pytest.raises(PolicyDeniedError):
        send(2, "session/new", {**filesystem, "mcpServers": [{}]}, 1)
    send(2, "session/new", filesystem, 1)
    receive({"jsonrpc": "2.0", "id": 2, "result": {"sessionId": session}})
    prompt = {
        "sessionId": session,
        "prompt": [{"type": "text", "text": "Summarize this."}],
    }
    with pytest.raises(PolicyDeniedError):
        send(3, "session/prompt", {**prompt, "sessionId": "ses_other"}, 2)
    with pytest.raises(PolicyDeniedError):
        send(
            3,
            "session/prompt",
            {**prompt, "prompt": [{"type": "text", "text": " /review"}]},
            2,
        )
    send(3, "session/prompt", prompt, 2)
    with pytest.raises(InvalidRequestError):
        receive(
            {"jsonrpc": "2.0", "id": 9, "method": "fs/read_text_file", "params": {}}
        )
    receive({"jsonrpc": "2.0", "id": 3, "result": {"stopReason": "end_turn"}})
    with pytest.raises(PolicyDeniedError):
        send(4, "session/load", {**filesystem, "sessionId": "ses_other"}, 3)
    send(4, "session/load", {**filesystem, "sessionId": session}, 3)
    receive({"jsonrpc": "2.0", "id": 4, "result": {}})
    with pytest.raises(PolicyDeniedError):
        send(5, "session/prompt", prompt, 4)


@asynccontextmanager
async def _fixture(config, *, enabled=True, codex_enrolled=False):
    runtime = FakeBackend()
    runtime.opencode_image_reference = _IMAGE if enabled else None
    app = create_app(
        config,
        runtime=runtime,
        managed_models=frozenset({"codex-fixture"}) if codex_enrolled else frozenset(),
        enrollment_image_digest="sha256:" + "e" * 64 if codex_enrolled else None,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://fixture"
    ) as client:
        try:
            yield runtime, client
        finally:
            await app.state.managed_backend_sessions.shutdown()


class _Runner:
    workspace_key = _START["workspace_key"]

    def __init__(self, client, *, gate=None):
        self.client = client
        self.gate = gate
        self.admitted = asyncio.Event()
        self.paths = []

    async def ensure_ready(self, **kwargs):
        assert kwargs == {"expected_runtime": "docker", "require_digest": True}

    async def _request(
        self, method, path, json_body=None, *, raw_body=None, managed_session_token=None
    ):
        self.paths.append(path)
        headers = (
            {"x-sakura-session-token": managed_session_token}
            if managed_session_token
            else {}
        )
        response = await self.client.request(
            method, path, json=json_body, content=raw_body, headers=headers
        )
        response.raise_for_status()
        if path == _API:
            self.admitted.set()
            if self.gate is not None:
                await self.gate.wait()
        return response.json()


@pytest.mark.asyncio
async def test_opencode_probe_uses_managed_lease_and_returns_only_handshake(workspace):
    _, config = workspace
    async with _fixture(config) as (runtime, client):
        runner = _Runner(client)
        scope = uuid4()
        transport = SandboxOpenCodeTransport(
            runner, isolation_id=scope, image_digest=_IMAGE
        )
        with pytest.raises(OpenCodeError, match="probe_scope_required"):
            transport.open(OpenCodeLaunch(scope, "fixture/model"))
        await runtime.runtime_channel.outputs.put(line(_REPLY))
        result = await probe_opencode(
            transport, isolation_id=scope, read_idle_seconds=2
        )
        assert asdict(result) == {
            "backend": "opencode_acp",
            "version": "1.19.6",
            "protocol": 1,
            "model_available": False,
            "write_tools_available": False,
        }
        (launch,) = runtime.launches
        assert launch.workspace.path == workspace[0]
        assert launch.argv == OPENCODE_BACKEND_ARGV and launch.image_digest == _IMAGE
        assert (
            launch.read_only
            and launch.network_mode == "none"
            and launch.provider_binding is None
        )
        assert runtime.runtime_channel.sent.get_nowait() == line(_INITIALIZE)
        assert runtime.managed_cancelled == [launch.request_id]
        assert runner.paths[-1].endswith("/cancel")


@pytest.mark.asyncio
@pytest.mark.parametrize("codex_enrolled", [False, True])
async def test_opencode_daemon_admits_one_exact_handshake_and_owns_its_workspace(
    workspace,
    codex_enrolled,
):
    _, config = workspace
    async with _fixture(config, enabled=False, codex_enrolled=codex_enrolled) as (
        runtime,
        client,
    ):
        refused = await client.post(_API, json=_START)
        assert refused.status_code == 503 and runtime.launches == []
    async with _fixture(config, codex_enrolled=codex_enrolled) as (runtime, client):
        if codex_enrolled:
            assert (await client.post(_API, json=admission())).status_code == 403
        opened = await client.post(_API, json=_START)
        assert opened.status_code == 201
        token = opened.json()["data"]["session_token"]
        headers = {"x-sakura-session-token": token}
        path = f"{_API}/{_START['request_id']}"
        contended = await client.post(_API, json={**_START, "request_id": "contender"})
        assert contended.status_code == 409
        for frame in (
            {**_INITIALIZE, "method": "session/new"},
            {**_INITIALIZE, "method": "session/prompt"},
            {**_INITIALIZE, "method": "session/load"},
            {**_INITIALIZE, "params": {**_INITIALIZE["params"], "cwd": "/"}},
            {
                **_INITIALIZE,
                "params": {
                    "protocolVersion": 1,
                    "clientCapabilities": {"terminal": True},
                },
            },
            {**_INITIALIZE, "id": True},
        ):
            assert (
                await client.post(
                    f"{path}/stdin/0", content=line(frame), headers=headers
                )
            ).status_code == 403
        assert runtime.runtime_channel.sent.empty()
        assert (
            await client.post(
                f"{path}/stdin/0", content=line(_INITIALIZE), headers=headers
            )
        ).status_code == 200
        assert (
            await client.post(
                f"{path}/stdin/1", content=line(_INITIALIZE), headers=headers
            )
        ).status_code == 403
        await runtime.runtime_channel.outputs.put(line(_REPLY))
        output = await client.get(f"{path}/stdout/0", headers=headers)
        assert output.status_code == 200 and "agentCapabilities" not in output.text
        assert (
            await client.get(f"{path}/stdout/1", headers=headers)
        ).status_code == 409
        assert (await client.post(f"{path}/cancel", headers=headers)).json()[
            "data"
        ] == {"closed": True}


@pytest.mark.asyncio
async def test_wrong_image_or_cancelled_open_still_closes_managed_session(workspace):
    _, config = workspace
    async with _fixture(config) as (runtime, client):
        runner = _Runner(client)
        scope = uuid4()
        transport = SandboxOpenCodeTransport(
            runner, isolation_id=scope, image_digest="sha256:" + "e" * 64
        )
        with pytest.raises(OpenCodeError, match="disconnected"):
            await probe_opencode(transport, isolation_id=scope, read_idle_seconds=2)
        assert runtime.managed_cancelled == [runtime.launches[0].request_id]
        assert runtime.runtime_channel.sent.empty()

    async with _fixture(config) as (runtime, client):
        gate = asyncio.Event()
        runner = _Runner(client, gate=gate)
        transport = SandboxOpenCodeTransport(
            runner, isolation_id=scope, image_digest=_IMAGE
        )
        pending = asyncio.create_task(
            probe_opencode(transport, isolation_id=scope, read_idle_seconds=2)
        )
        try:
            await asyncio.wait_for(runner.admitted.wait(), 5)
            pending.cancel()
            gate.set()
            with pytest.raises(asyncio.CancelledError):
                await pending
            assert runtime.managed_cancelled == [runtime.launches[0].request_id]
            assert runtime.runtime_channel.sent.empty()
        finally:
            gate.set()
            await asyncio.gather(pending, return_exceptions=True)


@pytest.mark.asyncio
async def test_wrong_peer_version_terminates_session_without_exposing_peer_data(
    workspace,
):
    _, config = workspace
    async with _fixture(config) as (runtime, client):
        peer = {
            **_REPLY["result"],
            "agentInfo": {
                "name": "OpenCode",
                "version": "0.0.0",
                "title": "private-peer-field",
            },
        }
        await runtime.runtime_channel.outputs.put(line({**_REPLY, "result": peer}))
        scope = uuid4()
        transport = SandboxOpenCodeTransport(
            _Runner(client), isolation_id=scope, image_digest=_IMAGE
        )
        with pytest.raises(OpenCodeError, match="^opencode_disconnected$") as failure:
            await probe_opencode(transport, isolation_id=scope, read_idle_seconds=2)
        assert "private-peer-field" not in str(failure.value)
        assert runtime.managed_cancelled == [runtime.launches[0].request_id]
