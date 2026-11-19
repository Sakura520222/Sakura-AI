"""App/daemon boundary tests use ASGI, SQLite and an in-memory provider only."""

from __future__ import annotations

import asyncio
import hashlib
import json
from contextlib import asynccontextmanager
from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from sakura_ai_sandboxer.app import create_app
from sakura_ai_sandboxer.config import SandboxdConfig
from sakura_ai_sandboxer.errors import RuntimeUnavailableError
from sakura_ai_sandboxer.provider_socket import (
    PROVIDER_READ_PROGRESS_FRAME,
    ProviderSocket,
)
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.core.ai_protocol.errors import ReviewCancelledError
from backend.core.time_service import now_utc
from backend.models.agent_team_models import AgentTeamTask
from backend.models.billing_models import BillingCallAttempt, BillingUsageCharge
from backend.models.service_execution_models import ServiceExecutionOwnership
from backend.services.agent_team.execution import execution_workspace_key
from backend.services.agent_team.workspace_service import AgentTeamWorkspaceService
from backend.services.billing_context import bind_billing_context
from backend.services.billing_service import BillingError
from backend.services.codex_provider_control import CodexProviderControl
from backend.services.codex_registration_authority import CodexRegistrationAuthority
from backend.services.codex_responses_meter import CodexResponsesRejected
from backend.services.service_execution_capacity import ExecutionOwnership
from sandboxer.tests.test_managed_sessions import FakeBackend
from tests.test_billing_usage_attribution import sql_runtime as runtime_fixture
from tests.test_codex_responses_meter import (
    _CONTEXT,
    _SCOPE,
    _USAGE,
    _completed,
    _created,
    _price,
    _sse,
    _upstream_candidate,
)

sql_runtime = runtime_fixture
_DIGEST = "sha256:" + "a" * 64
_BASE = "/v1/runtime-sessions"
_LEASE = ExecutionOwnership(
    "e" * 32, _CONTEXT.operation_id, "agent", "fixture-owner", 50
)
_INPUT = {
    "model": _SCOPE.model_id,
    "input": [{"role": "user", "content": [{"type": "input_text", "text": "fixture"}]}],
    "instructions": "Fixture text.",
    "stream": True,
    "store": False,
    "tools": [],
}


class ControlError(RuntimeError):
    pass


class Runner:
    def __init__(self, root, workspace, transport):
        self.config = SimpleNamespace(expected_runner_image_digest=_DIGEST)
        self.workspace_service = AgentTeamWorkspaceService(base_dir=root)
        self.workspace_key = execution_workspace_key(workspace, self.workspace_service)
        self.transport = transport
        self.lose_open_response = False
        self.captured = None

    async def _request(
        self, method, path, json_body=None, *, managed_session_token=None
    ):
        headers = (
            {"x-sakura-session-token": managed_session_token}
            if managed_session_token
            else None
        )
        response = await self.transport.request(
            method, path, json=json_body, headers=headers
        )
        if response.is_error:
            raise ControlError(response.json()["error"])
        body = response.json()
        if self.lose_open_response and path == f"{_BASE}/registered":
            self.captured = body["data"]
            raise TimeoutError("lost private UDS response")
        return body


class Stream(httpx.AsyncByteStream):
    def __init__(self, *, hold=False):
        self.hold = hold
        self.started = asyncio.Event()
        self.closed = asyncio.Event()

    async def __aiter__(self):
        try:
            yield b": fixture upstream byte progress\n\n"
            yield _sse(_created())
            self.started.set()
            if self.hold:
                await asyncio.Event().wait()
            yield _sse({"type": "response.output_text.delta", "delta": "fixture"})
            yield _sse(_completed(_USAGE))
        finally:
            self.closed.set()


class Boundary:
    def __init__(self, root, workspace, factory, engine):
        self.root = root
        self.workspace = workspace
        self.factory = factory
        self.engine = engine
        self.revoke_policy = False

    def attempts(self):
        with Session(self.engine) as db:
            return db.scalars(select(BillingCallAttempt)).all()

    async def authorizer(self, scope):
        return (
            not self.revoke_policy
            and scope.task_id == _SCOPE.task_id
            and scope.execution_round == 3
            and scope.model_id == _SCOPE.model_id
            and scope.lease_fingerprint
            == hashlib.sha256(_LEASE.token.encode()).hexdigest()
            and scope.workspace_key
            == execution_workspace_key(
                self.workspace, AgentTeamWorkspaceService(base_dir=self.root)
            )
        )

    @asynccontextmanager
    async def daemon(self, *, registered=True):
        runtime = FakeBackend()
        authority = CodexRegistrationAuthority()

        async def authorize(scope):
            return await self.authorizer(scope) and await authority.authorize(
                scope.model_dump(mode="json", exclude_none=True)
            )

        app = create_app(
            SandboxdConfig(workspace_root=str(self.root), runner_image_digest=_DIGEST),
            runtime=runtime,
            managed_models=frozenset({_SCOPE.model_id, "other-model"}),
            authorize_provider_registration=authorize if registered else None,
        )
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://fixture"
            ) as http:
                runner = Runner(self.root, self.workspace, http)
                control = CodexProviderControl(
                    runner,
                    task_id=_SCOPE.task_id,
                    execution_round=3,
                    owner=_LEASE,
                    candidate=_upstream_candidate(),
                    session_factory=self.factory,
                    read_idle=2,
                    poll_seconds=0.003,
                    authority=authority,
                )
                yield runtime, runner, control
        finally:
            await app.state.managed_backend_sessions.shutdown()

    def revoke_lease(self):
        with Session(self.engine) as db:
            db.get(ServiceExecutionOwnership, _LEASE.token).state = "released"
            db.commit()


@pytest_asyncio.fixture
async def boundary(tmp_path, sql_runtime):
    factory, engine, _ = sql_runtime
    await _price(sql_runtime)
    root = tmp_path / "workspaces"
    workspace = root / "owner" / "repo" / "task"
    workspace.mkdir(parents=True)
    with Session(engine) as db:
        db.add(
            AgentTeamTask(
                id=_SCOPE.task_id,
                title="Fixture",
                source_type="manual",
                repo_full_name="owner/repo",
                repo_owner="owner",
                repo_name="repo",
                workspace_path=str(workspace),
                status="iterating",
                execution_round=3,
                billing_operation_id=_CONTEXT.operation_id,
            )
        )
        db.add(
            ServiceExecutionOwnership(
                token=_LEASE.token,
                owner_id=_LEASE.owner_id,
                operation_id=_LEASE.operation_id,
                user_id=_CONTEXT.user_id,
                state="running",
                feature="agent",
                expires_at=now_utc() + timedelta(minutes=5),
            )
        )
        db.commit()
    return Boundary(root, workspace, factory, engine)


def stream_for(runtime):
    return runtime.launches[-1].provider_binding.open_metered_stream(_INPUT)


async def collect(stream):
    return [line async for line in stream if line.startswith(b"data: ")]


async def collect_socket_response(runtime, monkeypatch):
    launch = runtime.launches[-1]
    relay = ProviderSocket(
        launch.workspace.path,
        launch.provider_binding,
        uid=65532,
        gid=65532,
        read_idle=2,
        max_response_bytes=32_768,
    )
    monkeypatch.setattr(relay, "verify", lambda: None)

    class Writer:
        def __init__(self):
            self.writes = []

        def write(self, payload):
            self.writes.append(payload)

        async def drain(self):
            pass

    writer = Writer()
    await relay._send_stream(_INPUT, writer)
    assert writer.writes[0].startswith(b"HTTP/1.1 200")
    assert writer.writes[-1] == b"0\r\n\r\n"
    assert any(PROVIDER_READ_PROGRESS_FRAME in chunk for chunk in writer.writes)
    return [
        chunk.split(b"\r\n", 1)[1][:-2]
        for chunk in writer.writes[1:-1]
        if b"\r\ndata: " in chunk
    ]


@pytest.mark.asyncio
async def test_registered_boundary_streams_one_durable_billed_call_and_default_is_disabled(
    boundary,
    monkeypatch,
):
    with bind_billing_context(_CONTEXT):
        async with boundary.daemon(registered=False) as (runtime, runner, _):
            assert (
                await runner.transport.post(f"{_BASE}/registered", json={})
            ).status_code == 404
        async with boundary.daemon() as (runtime, runner, control):
            session = await control.open()
            assert session.session_token not in repr(session)
            assert _LEASE.token not in repr(runtime.launches[-1])
            url = f"{_BASE}/{session.request_id}/provider/request"
            assert (
                await runner.transport.get(
                    url, headers={"x-sakura-session-token": "x" * 43}
                )
            ).status_code == 403
            assert runtime.launches[-1].provider_binding.model_id == _SCOPE.model_id
            calls = []

            def provider(request):
                calls.append(request)
                assert json.loads(request.content) == _INPUT
                assert (
                    len(boundary.attempts()) == 1
                    and boundary.attempts()[0].state == "started"
                )
                return httpx.Response(
                    200, stream=Stream(), headers={"Content-Type": "text/event-stream"}
                )

            async with httpx.AsyncClient(
                transport=httpx.MockTransport(provider)
            ) as client:
                frames, _ = await asyncio.wait_for(
                    asyncio.gather(
                        collect_socket_response(runtime, monkeypatch),
                        control.relay_once(session, provider_client=client),
                    ),
                    4,
                )
                await control.relay_once(session, provider_client=client)
            assert len(calls) == 1
            assert [json.loads(frame[6:])["type"] for frame in frames] == [
                "response.created",
                "response.output_text.delta",
                "response.completed",
            ]
            assert boundary.attempts()[0].state == "usage_known"
            with Session(boundary.engine) as db:
                assert len(db.scalars(select(BillingUsageCharge)).all()) == 1
            await control.close(session)


@pytest.mark.asyncio
async def test_lost_open_ack_and_denied_scope_cannot_start_replacement(boundary):
    with bind_billing_context(_CONTEXT):
        async with boundary.daemon() as (runtime, runner, control):
            boundary.revoke_policy = True
            with pytest.raises(ControlError, match="POLICY_DENIED"):
                await control.open()
            assert not runtime.launches
            boundary.revoke_policy = False
            runner.lose_open_response = True
            with pytest.raises(TimeoutError):
                await control.open()
            runner.lose_open_response = False
            with pytest.raises(ControlError, match="REQUEST_CONFLICT"):
                await control.open()
            assert len(runtime.launches) == 1 and not boundary.attempts()


@pytest.mark.asyncio
async def test_lease_revoke_cancels_provider_without_waiting_for_sse_progress(boundary):
    with bind_billing_context(_CONTEXT):
        async with boundary.daemon() as (runtime, _, control):
            session = await control.open()
            stream = Stream(hold=True)
            reader = asyncio.create_task(collect(stream_for(runtime)))
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(
                    lambda _: httpx.Response(
                        200,
                        stream=stream,
                        headers={"Content-Type": "text/event-stream"},
                    )
                )
            ) as client:
                controller = asyncio.create_task(
                    control.relay_once(session, provider_client=client)
                )
                await asyncio.wait_for(stream.started.wait(), 2)
                boundary.revoke_lease()
                with pytest.raises(ReviewCancelledError):
                    await asyncio.wait_for(controller, 2)
            with pytest.raises(RuntimeUnavailableError):
                await asyncio.wait_for(reader, 2)
            assert stream.closed.is_set()
            assert boundary.attempts()[0].state == "pending_reconciliation"
            assert runtime.managed_cancelled == [runtime.launches[-1].request_id]
            with pytest.raises(ReviewCancelledError):
                await control.open()


@pytest.mark.asyncio
async def test_daemon_restart_cannot_replay_unknown_upstream_send(boundary):
    with bind_billing_context(_CONTEXT):
        calls = []

        def unknown(_):
            calls.append(1)
            raise httpx.ReadError("fixture interrupted before upstream acknowledgement")

        async with httpx.AsyncClient(transport=httpx.MockTransport(unknown)) as client:
            async with boundary.daemon() as (runtime, _, control):
                first = await control.open()
                reader = asyncio.create_task(collect(stream_for(runtime)))
                with pytest.raises(httpx.ReadError):
                    await control.relay_once(first, provider_client=client)
                with pytest.raises(RuntimeUnavailableError):
                    await reader
            async with boundary.daemon() as (runtime, _, control):
                resumed = await control.open()
                assert resumed.request_id == first.request_id
                assert resumed.session_token != first.session_token
                reader = asyncio.create_task(collect(stream_for(runtime)))
                with pytest.raises(
                    CodexResponsesRejected, match="already admitted"
                ) as duplicate:
                    await control.relay_once(resumed, provider_client=client)
                assert isinstance(duplicate.value.__cause__, BillingError)
                assert duplicate.value.__cause__.code == "duplicate_actual_request"
                await control.close(resumed)
                with pytest.raises(RuntimeUnavailableError):
                    await reader
        assert len(calls) == len(boundary.attempts()) == 1


@pytest.mark.asyncio
async def test_control_replay_does_not_abort_live_provider_owner(boundary):
    with bind_billing_context(_CONTEXT):
        async with boundary.daemon() as (runtime, _, control):
            session = await control.open()
            progress = asyncio.Event()
            continue_provider = asyncio.Event()

            class Held(httpx.AsyncByteStream):
                async def __aiter__(self):
                    yield _sse(_created())
                    await continue_provider.wait()
                    yield _sse(_completed(_USAGE))

            async def receive():
                async for frame in stream_for(runtime):
                    if b"response.created" in frame:
                        progress.set()

            async with httpx.AsyncClient(
                transport=httpx.MockTransport(
                    lambda _: httpx.Response(
                        200,
                        stream=Held(),
                        headers={"Content-Type": "text/event-stream"},
                    )
                )
            ) as client:
                consumer = asyncio.create_task(receive())
                active = asyncio.create_task(
                    control.relay_once(session, provider_client=client)
                )
                try:
                    await asyncio.wait_for(progress.wait(), 2)
                    with pytest.raises(
                        CodexResponsesRejected, match="cannot be resumed"
                    ):
                        await control.relay_once(session, provider_client=client)
                    assert not runtime.managed_cancelled
                finally:
                    continue_provider.set()
                    await asyncio.wait_for(asyncio.gather(active, consumer), 2)
            assert (
                len(boundary.attempts()) == 1
                and boundary.attempts()[0].state == "usage_known"
            )
            await control.close(session)


@pytest.mark.asyncio
async def test_frame_replay_is_same_sequence_only_and_policy_revokes_access(boundary):
    with bind_billing_context(_CONTEXT):
        async with boundary.daemon() as (runtime, runner, control):
            session = await control.open()
            headers = {"x-sakura-session-token": session.session_token}
            base = f"{_BASE}/{session.request_id}/provider"
            stream = stream_for(runtime)
            first = asyncio.create_task(anext(stream))
            for attempt in range(100):
                result = (
                    await runner.transport.get(f"{base}/request", headers=headers)
                ).json()["data"]
                if result["state"] == "ready":
                    break
                await asyncio.sleep(0.001)
            else:
                pytest.fail("no provider request was admitted")
            # A read retry returns the same request and never changes identity.
            assert (
                await runner.transport.get(f"{base}/request", headers=headers)
            ).json()["data"] == result
            frame = {
                "call_id": result["call_id"],
                "sequence": 0,
                "kind": "event",
                "event": _created(),
            }
            wrong_scope = {**frame, "call_id": "e" * 32}
            assert (
                await runner.transport.post(
                    f"{base}/frame", json=wrong_scope, headers=headers
                )
            ).status_code == 409
            assert (
                await runner.transport.post(
                    f"{base}/frame", json=frame, headers=headers
                )
            ).status_code == 200
            assert (
                await runner.transport.post(
                    f"{base}/frame", json=frame, headers=headers
                )
            ).status_code == 200
            assert (
                await first
                == b"data: "
                + json.dumps(_created(), separators=(",", ":")).encode()
                + b"\n\n"
            )
            bad_order = {**frame, "sequence": 3}
            assert (
                await runner.transport.post(
                    f"{base}/frame", json=bad_order, headers=headers
                )
            ).status_code == 409
            tool = {
                **frame,
                "sequence": 1,
                "event": {
                    "type": "response.output_item.added",
                    "item": {"type": "function_call"},
                },
            }
            assert (
                await runner.transport.post(f"{base}/frame", json=tool, headers=headers)
            ).status_code == 422
            attachment = {
                **frame,
                "sequence": 1,
                "event": {
                    "type": "response.output_item.done",
                    "item": {
                        "type": "message",
                        "role": "assistant",
                        "content": [
                            {
                                "type": "output_text",
                                "text": "fixture",
                                "annotations": [
                                    {"type": "file_citation", "file_id": "fixture"}
                                ],
                            }
                        ],
                    },
                },
            }
            assert (
                await runner.transport.post(
                    f"{base}/frame",
                    json=attachment,
                    headers=headers,
                )
            ).status_code == 422
            boundary.revoke_policy = True
            assert (
                await runner.transport.get(f"{base}/status", headers=headers)
            ).status_code == 403
            with pytest.raises(RuntimeUnavailableError):
                await anext(stream)
            assert not boundary.attempts()


@pytest.mark.asyncio
async def test_native_eof_after_terminal_event_preserves_completed_broker_receipt():
    from sakura_ai_sandboxer.managed_provider_broker import (
        ProviderBroker,
        ProviderFrame,
        RegisteredProviderStart,
    )

    broker = ProviderBroker(
        RegisteredProviderStart(
            backend="codex_app_server",
            request_id="native-fixture",
            workspace_key="fixture-workspace",
            task_id=1,
            execution_round=1,
            lease_fingerprint="a" * 64,
            image_digest=_DIGEST,
            model_id=_SCOPE.model_id,
            read_idle_seconds=1.0,
        ),
        maximum_request_bytes=8192,
        on_progress=lambda: None,
    )
    stream = broker.open_stream(_INPUT)
    first_read = asyncio.create_task(anext(stream))
    await asyncio.sleep(0)
    created = ProviderFrame(
        call_id=broker.call_id, sequence=0, kind="event", event=_created()
    )
    broker.publish(created)
    assert b"response.created" in await first_read
    terminal = ProviderFrame(
        call_id=broker.call_id, sequence=1, kind="event", event=_completed(_USAGE)
    )
    broker.publish(terminal)
    ending_read = asyncio.create_task(anext(stream))
    await asyncio.sleep(0)
    assert not ending_read.done()
    seal = ProviderFrame(call_id=broker.call_id, sequence=2, kind="completed")
    assert broker.publish(seal) == {"state": "accepted", "sequence": 2}
    assert b"response.completed" in await ending_read
    await stream.aclose()
    assert broker.request() == {"state": "finished"}
    assert broker.publish(seal) == {"state": "accepted", "sequence": 2}
    # Even a valid second text request cannot share the first call receipt.
    with pytest.raises(RuntimeUnavailableError, match="no longer available"):
        await anext(broker.open_stream(_INPUT))
