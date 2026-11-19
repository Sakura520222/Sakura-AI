"""Opt-in Linux smoke against the pinned scratch Codex runner and synthetic SSE."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

_MODEL = "gpt-5.5"
_MARKER = "SAKURA_NATIVE_FIXTURE_OK"
_IMAGE = os.getenv("SAKURA_CODEX_TEXT_FIXTURE_IMAGE")
_ROOT = Path(__file__).resolve().parents[3]
_BASE = "/v1/runtime-sessions"

from tests.test_billing_usage_attribution import sql_runtime as runtime_fixture

sql_runtime = runtime_fixture


def _upstream_frames():
    part = {"type": "output_text", "text": _MARKER, "annotations": [], "logprobs": []}
    message = {
        "type": "message",
        "id": "msg_fixture",
        "role": "assistant",
        "status": "completed",
        "content": [part],
    }
    response = {
        "id": "resp_fixture",
        "object": "response",
        "created_at": 0,
        "status": "in_progress",
        "model": _MODEL,
        "output": [],
    }
    coordinate = {"item_id": "msg_fixture", "output_index": 0, "content_index": 0}
    events = [
        {"type": "response.created", "response": response},
        {
            "type": "response.output_item.added",
            "output_index": 0,
            "item": {**message, "status": "in_progress", "content": []},
        },
        {
            "type": "response.content_part.added",
            **coordinate,
            "part": {**part, "text": ""},
        },
        {
            "type": "response.output_text.delta",
            **coordinate,
            "delta": _MARKER,
            "logprobs": [],
        },
        {
            "type": "response.output_text.done",
            **coordinate,
            "text": _MARKER,
            "logprobs": [],
        },
        {"type": "response.content_part.done", **coordinate, "part": part},
        {"type": "response.output_item.done", "output_index": 0, "item": message},
        {
            "type": "response.completed",
            "response": {
                **response,
                "status": "completed",
                "output": [message],
                "usage": {
                    "input_tokens": 17,
                    "output_tokens": 5,
                    "total_tokens": 22,
                    "input_tokens_details": {"cached_tokens": 0},
                    "output_tokens_details": {"reasoning_tokens": 0},
                },
            },
        },
    ]
    for sequence, event in enumerate(events):
        yield (
            b"data: "
            + json.dumps({**event, "sequence_number": sequence}).encode()
            + b"\n\n"
        )


class SyntheticSSE(httpx.AsyncByteStream):
    async def __aiter__(self):
        for frame in _upstream_frames():
            yield frame


class Wire:
    def __init__(self, control, session, client):
        self.control, self.session, self.client = control, session, client
        self.path = f"{_BASE}/{session.request_id}"
        self.headers = {"x-sakura-session-token": session.session_token}
        self.written = self.read = 0
        self.methods = []
        self.events = []

    async def send_line(self, data):
        frame = json.loads(data)
        method = frame.get("method")
        assert method in {"initialize", "initialized", "thread/start", "turn/start"}
        self.methods.append(method)
        response = await self.client.post(
            f"{self.path}/stdin/{self.written}", content=data, headers=self.headers
        )
        assert response.status_code == 200, response.json().get("error")
        self.written += 1

    async def receive_line(self, maximum_bytes):
        while True:
            response = await self.client.get(
                f"{self.path}/stdout/{self.read}", headers=self.headers
            )
            assert response.status_code == 200, (
                self.read,
                self.events,
                response.json(),
            )
            data = response.json()["data"]
            if data["state"] == "pending":
                continue
            assert data["state"] == "ready"
            self.read += 1
            line = data["line"].encode()
            assert len(line) <= maximum_bytes
            frame = json.loads(line)
            method = frame.get("method")
            if frame.get("id") == 1 and "result" in frame:
                assert "0.170.0" in frame["result"]["userAgent"]
                assert frame["result"]["platformOs"] == "linux"
            if method:
                self.events.append(method)
            if method == "error" or "error" in frame:
                value = frame.get("error") or frame.get("params", {}).get("error")
                pytest.fail(f"native synthetic turn failed: {value}")
            return line

    async def aclose(self):
        await self.control.close(self.session)


async def _serve_daemon(root, instance, image):
    import uvicorn
    from sakura_ai_sandboxer.app import create_app
    from sakura_ai_sandboxer.config import SandboxdConfig
    from sakura_ai_sandboxer.docker_runtime import DockerRuntimeAdapter
    from sakura_ai_sandboxer.provider_registration_ipc import UnixProviderAuthorizer
    from sakura_ai_sandboxer.server import (
        _bind_secure_socket,
        validate_socket_filesystem,
    )

    config = SandboxdConfig(
        socket_path=str(root / "daemon" / "control.sock"),
        socket_owner=0,
        socket_group=9473,
        workspace_root=str(root / "workspace"),
        runtime_name="docker",
        runner_image_digest=image,
        instance_id=instance,
        egress_network="none",
        cleanup_margin_seconds=10,
    )
    app = create_app(
        config,
        runtime=DockerRuntimeAdapter(config, enable_managed_backend=True),
        managed_models=frozenset({_MODEL}),
        authorize_provider_registration=UnixProviderAuthorizer(
            root / "authority",
            app_uid=0,
            app_gid=os.getegid(),
        ),
    )
    _, path = validate_socket_filesystem(config)
    listener = _bind_secure_socket(config, path)
    try:
        server = uvicorn.Server(
            uvicorn.Config(
                app,
                log_level="error",
                access_log=False,
                timeout_graceful_shutdown=10,
            )
        )
        await server.serve(sockets=[listener])
    finally:
        listener.close()
        path.unlink(missing_ok=True)


async def _wait_ready(client, daemon):
    async with asyncio.timeout(12):
        while True:
            if daemon.returncode is not None:
                pytest.fail((await daemon.stderr.read(4096)).decode(errors="replace"))
            try:
                if (await client.get("/v1/health")).status_code == 200:
                    return
            except httpx.TransportError:
                pass
            await asyncio.sleep(0.025)


@pytest.mark.skipif(
    not _IMAGE or sys.platform != "linux" or getattr(os, "geteuid", lambda: -1)() != 0,
    reason="Set SAKURA_CODEX_TEXT_FIXTURE_IMAGE to a pinned local Linux image ID and run the isolated Docker fixture as root",
)
@pytest.mark.asyncio
async def test_pinned_codex_text_turn_through_unix_ipc_and_ledger(sql_runtime):
    from sqlalchemy import select
    from sqlalchemy.orm import Session

    from backend.core.ai_protocol.models import ProtocolFamily
    from backend.core.time_service import now_utc
    from backend.models.agent_team_models import AgentTeamTask
    from backend.models.ai_usage_models import AIUsageRecord
    from backend.models.billing_models import BillingCallAttempt, BillingUsageCharge
    from backend.models.service_execution_models import ServiceExecutionOwnership
    from backend.services.agent_team.sandbox_client import SandboxExecutionRunner
    from backend.services.agent_team.workspace_service import AgentTeamWorkspaceService
    from backend.services.billing_context import BillingContext, bind_billing_context
    from backend.services.billing_service import BillingService
    from backend.services.codex_app_server import CodexAppServerSession
    from backend.services.codex_provider_control import CodexProviderControl
    from backend.services.codex_registration_authority import CodexRegistrationAuthority
    from backend.services.service_execution_capacity import ExecutionOwnership
    from tests.test_billing_usage_attribution import fund_and_price
    from tests.test_unified_client_fallback import _candidate

    factory, engine, _ = sql_runtime
    candidate = _candidate(
        ProtocolFamily.OPENAI_RESPONSES,
        _MODEL,
        account_id="fixture-account",
        credential="",
    )
    candidate = replace(
        candidate, endpoint=replace(candidate.endpoint, chat_path="responses")
    )
    price = await fund_and_price(factory, provider=candidate.provider.id, model=_MODEL)
    async with factory() as db:
        await BillingService(db).publish_price(
            candidate.provider.id,
            _MODEL,
            "chat",
            price,
            actor_id=1,
            account_id=candidate.account_id,
        )
        await db.commit()

    label = "s745-native-" + uuid4().hex[:14]
    context = BillingContext(1, "native-codex-fixture", "agent_task", {"task_id": 73})
    owner = ExecutionOwnership(
        uuid4().hex, context.operation_id, "agent", "native-smoke", 90
    )
    with tempfile.TemporaryDirectory(prefix="s745-nt-", dir="/tmp") as path:
        root = Path(path)
        workspace = root / "workspace" / "scratch"
        workspace.mkdir(parents=True)
        for name in ("authority", "daemon"):
            (root / name).mkdir(mode=0o750)
        (root / "authority").chmod(0o750)
        assert not list(workspace.iterdir())
        with Session(engine) as db:
            db.add(
                AgentTeamTask(
                    id=73,
                    title="Synthetic turn",
                    source_type="manual",
                    repo_full_name="fixture/plain-text",
                    repo_owner="fixture",
                    repo_name="plain-text",
                    workspace_path=str(workspace),
                    status="iterating",
                    execution_round=1,
                    billing_operation_id=context.operation_id,
                )
            )
            db.add(
                ServiceExecutionOwnership(
                    token=owner.token,
                    owner_id=owner.owner_id,
                    operation_id=owner.operation_id,
                    user_id=context.user_id,
                    state="running",
                    feature="agent",
                    expires_at=now_utc() + timedelta(minutes=2),
                )
            )
            db.commit()

        authority = CodexRegistrationAuthority()
        async with authority.serve(
            root / "authority", daemon_uid=0, daemon_gid=os.getegid()
        ):
            daemon = await asyncio.create_subprocess_exec(
                sys.executable,
                str(Path(__file__).resolve()),
                str(root),
                label,
                _IMAGE,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
                env={
                    "PATH": "/usr/bin:/bin",
                    "PYTHONDONTWRITEBYTECODE": "1",
                    "PYTHONPATH": os.pathsep.join(
                        (str(_ROOT), str(_ROOT / "sandboxer" / "src"))
                    ),
                },
            )
            try:
                endpoint = str(root / "daemon" / "control.sock")
                async with httpx.AsyncClient(
                    transport=httpx.AsyncHTTPTransport(uds=endpoint),
                    base_url="http://sandboxd",
                    timeout=18,
                ) as client:
                    await _wait_ready(client, daemon)
                    runner = SandboxExecutionRunner(
                        str(workspace),
                        AgentTeamWorkspaceService(base_dir=workspace.parent),
                        socket_path=endpoint,
                        socket_root=str(root / "daemon"),
                        expected_runtime="docker",
                        expected_instance_id=label,
                        expected_runner_image_digest=_IMAGE,
                        deploy_mode="source",
                    )
                    with bind_billing_context(context):
                        control = CodexProviderControl(
                            runner,
                            task_id=73,
                            execution_round=1,
                            owner=owner,
                            candidate=candidate,
                            read_idle=8,
                            session_factory=factory,
                            authority=authority,
                        )
                        managed = await control.open()
                        wire = Wire(control, managed, client)
                        native = CodexAppServerSession(wire)
                        calls = []

                        async def mock(request):
                            calls.append(request)
                            assert request.url.host == "example.test"
                            assert (
                                "authorization" not in request.headers
                                and "x-api-key" not in request.headers
                            )
                            body = json.loads(request.content)
                            assert (
                                body["model"] == _MODEL
                                and body["tools"] == []
                                and body["store"] is False
                            )
                            assert set(body) <= {
                                "model",
                                "input",
                                "instructions",
                                "stream",
                                "store",
                                "tools",
                            }
                            with Session(engine) as transaction:
                                attempts = transaction.scalars(
                                    select(BillingCallAttempt)
                                ).all()
                                assert (
                                    len(attempts) == 1
                                    and attempts[0].state == "started"
                                )
                            return httpx.Response(
                                200,
                                stream=SyntheticSSE(),
                                headers={"Content-Type": "text/event-stream"},
                            )

                        try:
                            identifiers = (
                                await asyncio.to_thread(
                                    subprocess.check_output,
                                    [
                                        "docker",
                                        "ps",
                                        "-q",
                                        "--filter",
                                        f"label=ai.sakura.instance-id={label}",
                                    ],
                                )
                            ).split()
                            assert len(identifiers) == 1
                            info = json.loads(
                                await asyncio.to_thread(
                                    subprocess.check_output,
                                    ["docker", "inspect", identifiers[0]],
                                )
                            )[0]
                            assert (
                                info["HostConfig"]["NetworkMode"] == "none"
                                and info["HostConfig"]["ReadonlyRootfs"]
                            )
                            assert info["Config"]["User"] == "65532:65532"
                            mounts = {
                                m["Destination"]: m
                                for m in info["Mounts"]
                                if m["Type"] == "bind"
                            }
                            assert set(mounts) == {"/workspace", "/run/sakura-provider"}
                            assert all(not mount["RW"] for mount in mounts.values())
                            assert Path(
                                mounts["/workspace"]["Source"]
                            ) == workspace and not list(workspace.iterdir())
                            assert not {
                                field.partition("=")[0]
                                for field in info["Config"]["Env"]
                            } & {"OPENAI_API_KEY", "ANTHROPIC_API_KEY"}
                            text = []

                            async def append(delta):
                                text.append(delta)

                            await asyncio.wait_for(native.initialize(), 10)
                            await asyncio.wait_for(native.open_thread(model=_MODEL), 10)
                            async with httpx.AsyncClient(
                                transport=httpx.MockTransport(mock)
                            ) as provider:
                                async with (
                                    asyncio.timeout(20),
                                    asyncio.TaskGroup() as group,
                                ):
                                    turn = group.create_task(
                                        native.run_turn(
                                            "Return the synthetic fixture marker only.",
                                            on_delta=append,
                                        )
                                    )
                                    group.create_task(
                                        control.relay_once(
                                            managed, provider_client=provider
                                        )
                                    )
                            assert (
                                turn.result().status == "completed"
                                and "".join(text) == _MARKER
                            )
                            assert (
                                len(calls) == 1
                                and wire.events.count("turn/completed") == 1
                            )
                            assert wire.methods == [
                                "initialize",
                                "initialized",
                                "thread/start",
                                "turn/start",
                            ]
                            with Session(engine) as transaction:
                                attempt = transaction.scalars(
                                    select(BillingCallAttempt)
                                ).one()
                                usage = transaction.scalars(select(AIUsageRecord)).one()
                                charge = transaction.scalars(
                                    select(BillingUsageCharge)
                                ).one()
                                assert (
                                    attempt.state == "usage_known"
                                    and attempt.account_id == "fixture-account"
                                )
                                assert (
                                    usage.input_tokens == 17
                                    and usage.output_tokens == 5
                                    and usage.usage_complete
                                )
                                assert charge.usage_record_key == usage.record_key
                            print(
                                json.dumps(
                                    {
                                        "native_turn": "completed",
                                        "exact_marker": True,
                                        "provider_calls": 1,
                                        "ledger_input": 17,
                                        "ledger_output": 5,
                                        "native_usage_diagnostic": turn.result().usage_event_observed,
                                        "network_none": True,
                                        "no_repository": True,
                                    }
                                )
                            )
                        finally:
                            await native.aclose()
            finally:
                if daemon.returncode is None:
                    daemon.terminate()
                    try:
                        await asyncio.wait_for(daemon.wait(), 15)
                    except TimeoutError:
                        daemon.kill()
                        await daemon.wait()
                assert not (
                    await asyncio.to_thread(
                        subprocess.check_output,
                        [
                            "docker",
                            "ps",
                            "-aq",
                            "--filter",
                            f"label=ai.sakura.instance-id={label}",
                        ],
                    )
                ).strip()


if __name__ == "__main__":
    root, instance, image = sys.argv[1:]
    asyncio.run(_serve_daemon(Path(root), instance, image))
