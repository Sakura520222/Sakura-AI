"""Exercise the managed protocol with an in-process backend. No external launch."""

import asyncio
import json
from contextlib import asynccontextmanager

import httpx
import pytest
from sakura_ai_sandboxer import managed_sessions
from sakura_ai_sandboxer.app import create_app
from sakura_ai_sandboxer.config import SandboxdConfig
from sakura_ai_sandboxer.docker_runtime import _workspace_key_for_relative_identity
from sakura_ai_sandboxer.errors import CleanupFailedError, RequestConflictError
from sakura_ai_sandboxer.managed_protocol import ManagedBackendStart
from sakura_ai_sandboxer.managed_provider_broker import RegisteredProviderStart
from sakura_ai_sandboxer.managed_sessions import ManagedBackendSessions
from sakura_ai_sandboxer.runtime import FakeRuntimeAdapter

from backend.services.codex_app_server import CodexAppServerSession

_BASE = "/v1/runtime-sessions"
_IMAGE = "sha256:" + "a" * 64
_MODEL = "fixture-model"


def line(frame: dict) -> bytes:
    return json.dumps(frame).encode() + b"\n"


class FakeChannel:
    def __init__(self):
        self.sent = asyncio.Queue()
        self.outputs = asyncio.Queue()
        self.read_calls = 0
        self.started_read = asyncio.Event()
        self.progress = None

    async def send_line(self, data):
        await self.sent.put(data)

    async def receive_line(self, maximum_bytes, *, on_progress):
        assert maximum_bytes <= 64 * 1024
        self.read_calls += 1
        self.progress = on_progress
        self.started_read.set()
        data = await self.outputs.get()
        if data:
            on_progress()
        return data


class FakeBackend(FakeRuntimeAdapter):
    def __init__(self):
        super().__init__()
        self.runtime_channel = FakeChannel()
        self.launches = []
        self.managed_cancelled = []
        self.cancelled_event = asyncio.Event()
        self.cancel_error = None

    async def open_backend(self, launch, *, cancel_event, deadline):
        assert deadline > asyncio.get_running_loop().time()
        assert not cancel_event.is_set()
        self.launches.append(launch)
        return self.runtime_channel

    async def cancel(self, request_id, *, deadline):
        if request_id not in {launch.request_id for launch in self.launches}:
            await super().cancel(request_id, deadline=deadline)
            return
        assert deadline > asyncio.get_running_loop().time()
        self.managed_cancelled.append(request_id)
        self.cancelled_event.set()
        if self.cancel_error:
            raise self.cancel_error


@pytest.fixture
def workspace(tmp_path):
    path = tmp_path / "owner" / "repo" / "task"
    path.mkdir(parents=True)
    return path, SandboxdConfig(
        workspace_root=str(tmp_path),
        runner_image_digest=_IMAGE,
        cleanup_margin_seconds=1,
    )


def admission(request_id="scope-1") -> dict:
    return {
        "backend": "codex_app_server",
        "request_id": request_id,
        "workspace_key": _workspace_key_for_relative_identity("owner/repo/task"),
    }


@asynccontextmanager
async def client_for(config, runtime=None):
    app = create_app(config, runtime=runtime, managed_models=frozenset({_MODEL}))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://fixture"
    ) as client:
        yield client, app


async def open_session(client, request_id="scope-1"):
    response = await client.post(_BASE, json=admission(request_id))
    assert response.status_code == 201
    assert response.headers["cache-control"] == "no-store"
    data = response.json()["data"]
    return {"x-sakura-session-token": data["session_token"]}


class FixtureWire:
    """Exercise the real Codex JSONL client over fake ASGI and backend IO."""

    def __init__(self, client, headers):
        self.client = client
        self.headers = headers
        self.sent = self.received = 0

    async def send_line(self, data):
        response = await self.client.post(
            f"{_BASE}/scope-1/stdin/{self.sent}", content=data, headers=self.headers
        )
        response.raise_for_status()
        self.sent += 1

    async def receive_line(self, maximum_bytes):
        while True:
            response = await self.client.get(
                f"{_BASE}/scope-1/stdout/{self.received}", headers=self.headers
            )
            response.raise_for_status()
            data = response.json()["data"]
            if data["state"] == "ready":
                result = data["line"].encode()
                assert len(result) <= maximum_bytes
                self.received += 1
                return result
            if data["state"] == "closed":
                return b""

    async def aclose(self):
        response = await self.client.post(
            f"{_BASE}/scope-1/cancel", headers=self.headers
        )
        response.raise_for_status()


@pytest.mark.asyncio
async def test_codex_client_round_trips_with_fixed_image_argv_and_scope(workspace):
    path, config = workspace
    runtime = FakeBackend()
    channel = runtime.runtime_channel
    async with client_for(config, runtime) as (client, app):
        headers = await open_session(client)
        launch = runtime.launches[0]
        assert launch.workspace.path == path
        assert launch.workspace.relative_identity == "owner/repo/task"
        assert launch.image_digest == _IMAGE
        assert launch.argv == (
            "/usr/local/bin/codex",
            "app-server",
            "--listen",
            "stdio://",
        )
        assert launch.read_only and launch.network_mode == "none"

        async def native():
            while True:
                request = json.loads(await channel.sent.get())
                method = request["method"]
                if method == "initialized":
                    continue
                if method == "initialize":
                    result = {}
                elif method == "thread/start":
                    result = {
                        "thread": {"id": "thread_fixture"},
                        "approvalPolicy": "never",
                        "approvalsReviewer": "user",
                        "sandbox": {"type": "readOnly", "networkAccess": False},
                    }
                else:
                    assert method == "turn/start"
                    result = {"turn": {"id": "turn_fixture"}}
                await channel.outputs.put(line({"id": request["id"], "result": result}))
                if method == "turn/start":
                    await channel.outputs.put(
                        line(
                            {
                                "method": "turn/completed",
                                "params": {
                                    "threadId": "thread_fixture",
                                    "turn": {
                                        "id": "turn_fixture",
                                        "status": "completed",
                                    },
                                },
                            }
                        )
                    )
                    return

        runner = asyncio.create_task(native())
        session = CodexAppServerSession(FixtureWire(client, headers))
        await session.initialize()
        assert await session.open_thread(model=_MODEL) == "thread_fixture"
        result = await session.run_turn("Summarize the smoke fixture")
        assert result.status == "completed"
        assert not result.usage_event_observed
        await runner
        await session.aclose()
        await app.state.managed_backend_sessions.shutdown()
        assert runtime.managed_cancelled == [launch.request_id]
        assert launch.request_id != "scope-1"


@pytest.mark.asyncio
async def test_default_runtime_is_unavailable_and_admission_body_has_no_launch_overrides(
    workspace,
):
    _, config = workspace
    async with client_for(config) as (client, _app):
        attempt = await client.post(_BASE, json=admission())
        assert attempt.status_code == 503
        assert attempt.json()["error"] == "RUNTIME_UNAVAILABLE"
        for rejected in (
            {"argv": ["/bin/sh"]},
            {"image_digest": "mutable"},
            {"cwd": "/host"},
            {"config": {"permissions": "anything"}},
            {"workspace_key": "../../secret"},
        ):
            response = await client.post(_BASE, json={**admission(), **rejected})
            assert response.status_code == 422
            assert response.json()["error"] == "INVALID_REQUEST"
        oversized = await client.post(_BASE, content=b"x" * 1025)
        assert oversized.status_code == 413


@pytest.mark.asyncio
async def test_token_and_sequence_fence_authenticate_and_prevent_duplicate_writes(
    workspace,
):
    _, config = workspace
    runtime = FakeBackend()
    async with client_for(config, runtime) as (client, _app):
        headers = await open_session(client)
        endpoint = f"{_BASE}/scope-1/stdin/0"
        frame = {"method": "initialized", "params": {}}
        missing = await client.post(endpoint, content=line(frame))
        unknown = await client.post(
            f"{_BASE}/other/stdin/0", content=line(frame), headers=headers
        )
        assert missing.json() == unknown.json()
        assert missing.status_code == unknown.status_code == 403
        for _ in range(2):
            sent = await client.post(endpoint, content=line(frame), headers=headers)
            assert sent.json()["data"] == {"sequence": 0, "delivered": True}
        assert runtime.runtime_channel.sent.qsize() == 1
        changed = await client.post(
            endpoint,
            content=line({"id": "refuse", "result": {"decision": "decline"}}),
            headers=headers,
        )
        assert changed.status_code == 409
        legacy_cancel = await client.post("/v1/executions/scope-1/cancel")
        assert legacy_cancel.status_code == 200 and not runtime.managed_cancelled
        assert (
            await client.post(f"{_BASE}/scope-1/cancel", headers=headers)
        ).status_code == 200
        assert (
            await client.post(f"{_BASE}/scope-1/cancel", headers=headers)
        ).status_code == 200
        assert (await client.post(_BASE, json=admission())).status_code == 409
        assert len(runtime.launches) == len(runtime.managed_cancelled) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "frame",
    [
        {"method": "thread/shellCommand", "id": 1, "params": {"command": "cat /host"}},
        {
            "method": "thread/start",
            "id": 1,
            "params": {
                "model": "other",
                "cwd": "/workspace",
                "sandbox": "read-only",
                "approvalPolicy": "never",
                "approvalsReviewer": "user",
            },
        },
        {
            "method": "thread/start",
            "id": 1,
            "params": {
                "model": _MODEL,
                "cwd": "/host",
                "sandbox": "read-only",
                "approvalPolicy": "never",
                "approvalsReviewer": "user",
            },
        },
        {
            "method": "thread/resume",
            "id": 1,
            "params": {"threadId": "other", "excludeTurns": True},
        },
        {"id": 4, "result": {"decision": "accept"}},
        {
            "id": 1,
            "method": "initialize",
            "params": {
                "clientInfo": {
                    "name": "sakura_ai",
                    "title": "Sakura AI",
                    "version": "0.1",
                },
                "capabilities": {"experimentalApi": True},
            },
        },
        {
            "id": 2,
            "method": "thread/start",
            "params": {
                "cwd": "/workspace",
                "sandbox": "read-only",
                "approvalPolicy": "never",
                "approvalsReviewer": "user",
                "model": _MODEL,
                "dynamicTools": [
                    {
                        "type": "function",
                        "name": "sakura_fixture_lookup_symbol",
                        "description": "Fixture lookup",
                        "inputSchema": {"type": "object"},
                    },
                ],
            },
        },
        {
            "id": 4,
            "result": {
                "success": True,
                "contentItems": [{"type": "inputText", "text": "Fixture lookup"}],
            },
        },
        {
            "id": 3,
            "method": "turn/start",
            "params": {
                "threadId": "thread_fixture",
                "input": [{"type": "text", "text": "Fixture"}],
                "approvalPolicy": "on-request",
                "approvalsReviewer": "user",
                "sandboxPolicy": {"type": "readOnly", "networkAccess": False},
            },
        },
        {
            "id": 3,
            "method": "turn/start",
            "params": {
                "threadId": "thread_fixture",
                "input": [{"type": "text", "text": "Fixture"}],
                "approvalPolicy": "never",
                "approvalsReviewer": "auto_review",
                "sandboxPolicy": {"type": "readOnly", "networkAccess": False},
            },
        },
        {
            "id": 3,
            "method": "turn/start",
            "params": {
                "threadId": "thread_fixture",
                "input": [{"type": "text", "text": "Fixture"}],
                "approvalPolicy": "never",
                "approvalsReviewer": "user",
                "sandboxPolicy": {"type": "externalSandbox", "networkAccess": "restricted"},
            },
        },
    ],
)
async def test_stdin_policy_rejects_unsafe_commands_configs_and_approvals(
    workspace, frame
):
    _, config = workspace
    runtime = FakeBackend()
    async with client_for(config, runtime) as (client, _app):
        headers = await open_session(client)
        result = await client.post(
            f"{_BASE}/scope-1/stdin/0", content=line(frame), headers=headers
        )
        assert result.status_code == 403
        assert runtime.runtime_channel.sent.empty()
        await client.post(f"{_BASE}/scope-1/cancel", headers=headers)


@pytest.mark.asyncio
async def test_cancelled_poll_can_retry_same_output_without_consuming_twice(workspace):
    _, config = workspace
    runtime = FakeBackend()
    sessions = ManagedBackendSessions(config, runtime, frozenset({_MODEL}))
    data = await sessions.open(ManagedBackendStart(**admission()))
    token = data["session_token"]
    polling = asyncio.create_task(sessions.read("scope-1", token, 0))
    await asyncio.wait_for(runtime.runtime_channel.started_read.wait(), 2)
    polling.cancel()
    with pytest.raises(asyncio.CancelledError):
        await polling
    output = line({"method": "thread/started", "params": {"thread": {"id": "fixture"}}})
    await runtime.runtime_channel.outputs.put(output)
    first = await sessions.read("scope-1", token, 0)
    assert await sessions.read("scope-1", token, 0) == first
    assert first["line"] == output.decode()
    assert runtime.runtime_channel.read_calls == 1
    await sessions.shutdown()


@pytest.mark.asyncio
async def test_idle_polling_does_not_prolong_lifetime(workspace):
    _, config = workspace
    runtime = FakeBackend()
    sessions = ManagedBackendSessions(
        config, runtime, frozenset({_MODEL}), idle_seconds=0.15, poll_seconds=0.02
    )
    data = await sessions.open(ManagedBackendStart(**admission()))
    token = data["session_token"]
    assert (await sessions.read("scope-1", token, 0))["state"] == "pending"
    assert (await sessions.read("scope-1", token, 0))["state"] == "pending"
    await asyncio.wait_for(runtime.cancelled_event.wait(), 2)
    await sessions.shutdown()
    assert runtime.managed_cancelled == [runtime.launches[0].request_id]


@pytest.mark.asyncio
async def test_registered_session_uses_its_provider_read_idle_limit(workspace):
    _, config = workspace
    runtime = FakeBackend()
    start = ManagedBackendStart(**admission())
    registration = RegisteredProviderStart(
        **start.model_dump(),
        task_id=1,
        execution_round=1,
        lease_fingerprint="b" * 64,
        image_digest=_IMAGE,
        model_id=_MODEL,
        read_idle_seconds=0.5,
    )

    async def authorize(scope):
        return scope == registration

    sessions = ManagedBackendSessions(
        config,
        runtime,
        frozenset({_MODEL}),
        enrollment_image_digest=_IMAGE,
        authorize_provider=authorize,
        idle_seconds=0.025,
        poll_seconds=0.02,
    )
    try:
        data = await sessions.open(start, registration=registration)
        token = data["session_token"]
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(runtime.cancelled_event.wait(), 0.1)
        assert (await sessions.read(start.request_id, token, 0))["state"] == "pending"
        await asyncio.wait_for(runtime.cancelled_event.wait(), 2)
    finally:
        await sessions.shutdown()


@pytest.mark.asyncio
async def test_native_io_progress_renews_idle_without_a_total_session_deadline(
    workspace, monkeypatch
):
    _, config = workspace
    runtime = FakeBackend()
    loop = asyncio.get_running_loop()
    offset = 0.0
    monkeypatch.setattr(managed_sessions, "_now", lambda: loop.time() + offset)
    sessions = ManagedBackendSessions(
        config, runtime, frozenset({_MODEL}), idle_seconds=1, poll_seconds=0.01
    )
    admitted = await sessions.open(ManagedBackendStart(**admission()))
    token = admitted["session_token"]
    assert (await sessions.read("scope-1", token, 0))["state"] == "pending"
    for _ in range(3):
        offset += 0.6
        runtime.runtime_channel.progress()
        await asyncio.sleep(0)
    assert (await sessions.read("scope-1", token, 0))["state"] == "pending"
    assert not runtime.cancelled_event.is_set()
    await sessions.shutdown()


@pytest.mark.asyncio
async def test_interrupted_input_with_unknown_acknowledgement_closes_instead_of_replaying(
    workspace,
):
    _, config = workspace
    runtime = FakeBackend()
    channel = runtime.runtime_channel
    sessions = ManagedBackendSessions(config, runtime, frozenset({_MODEL}))
    admitted = await sessions.open(ManagedBackendStart(**admission()))
    token = admitted["session_token"]

    async def wait_after_sending(content):
        await channel.sent.put(content)
        await asyncio.Event().wait()

    channel.send_line = wait_after_sending
    frame = line({"method": "initialized", "params": {}})
    pending = asyncio.create_task(sessions.write("scope-1", token, 0, frame))
    assert await asyncio.wait_for(channel.sent.get(), 2) == frame
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    await asyncio.wait_for(runtime.cancelled_event.wait(), 2)
    with pytest.raises(RequestConflictError):
        await sessions.write("scope-1", token, 0, frame)
    assert channel.sent.empty()
    await sessions.shutdown()


@pytest.mark.asyncio
async def test_oversized_native_output_is_unavailable_and_closes_session(workspace):
    _, config = workspace
    runtime = FakeBackend()
    async with client_for(config, runtime) as (client, _app):
        headers = await open_session(client)
        await runtime.runtime_channel.outputs.put(b"x" * (64 * 1024 + 1) + b"\n")
        response = await client.get(f"{_BASE}/scope-1/stdout/0", headers=headers)
        assert response.status_code == 503
        assert "xxxxx" not in response.text
        assert runtime.managed_cancelled == [runtime.launches[0].request_id]


@pytest.mark.asyncio
async def test_workspace_replacement_revokes_session_before_another_write(workspace):
    path, config = workspace
    runtime = FakeBackend()
    async with client_for(config, runtime) as (client, _app):
        headers = await open_session(client)
        path.rename(path.with_name("retired"))
        path.mkdir()
        result = await client.post(
            f"{_BASE}/scope-1/stdin/0",
            content=line({"method": "initialized", "params": {}}),
            headers=headers,
        )
        assert result.status_code == 403
        assert runtime.runtime_channel.sent.empty()
        assert runtime.managed_cancelled == [runtime.launches[0].request_id]


@pytest.mark.asyncio
async def test_unknown_cleanup_keeps_workspace_fenced_and_masks_error(workspace):
    _, config = workspace
    runtime = FakeBackend()
    runtime.cancel_error = RuntimeError("private runtime diagnostic")
    async with client_for(config, runtime) as (client, app):
        headers = await open_session(client)
        failed = await client.post(f"{_BASE}/scope-1/cancel", headers=headers)
        assert failed.json()["error"] == "CLEANUP_FAILED"
        assert "private runtime diagnostic" not in failed.text
        replacement = await client.post(_BASE, json=admission("replacement"))
        assert replacement.status_code == 409
        assert len(runtime.launches) == 1
        with pytest.raises(CleanupFailedError):
            await app.state.managed_backend_sessions.shutdown()


@pytest.mark.asyncio
async def test_pre_id_runtime_cleanup_failure_cannot_release_managed_session(workspace):
    _, config = workspace

    class UnknownStartup(FakeBackend):
        async def open_backend(self, launch, *, cancel_event, deadline):
            # An engine may create a container before returning its ID.
            # Runtime.cancel() can have no live lookup for this failure.
            raise CleanupFailedError("private engine diagnostic")

    runtime = UnknownStartup()
    async with client_for(config, runtime) as (client, app):
        result = await client.post(_BASE, json=admission())
        assert result.json()["error"] == "CLEANUP_FAILED"
        assert "private engine diagnostic" not in result.text
        assert (
            await client.post(_BASE, json=admission("replacement"))
        ).status_code == 409
        with pytest.raises(CleanupFailedError):
            await app.state.managed_backend_sessions.shutdown()
