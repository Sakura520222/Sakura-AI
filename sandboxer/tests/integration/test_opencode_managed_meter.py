"""Opt-in Linux proof of the production OpenCode launcher and App metering."""

import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
from contextlib import suppress
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import httpx
import pytest
import uvicorn
from sakura_ai_sandboxer.config import SandboxdConfig
from sakura_ai_sandboxer.provider_socket import (
    PROVIDER_READ_PROGRESS_FRAME,
    ProviderSocket,
    ProviderSocketBinding,
)
from sakura_ai_sandboxer.server import _bind_secure_socket, create_deployment_app
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.core.time_service import now_utc
from backend.models.agent_team_models import AgentTeamTask
from backend.models.ai_usage_models import AIUsageRecord
from backend.models.billing_models import BillingCallAttempt, BillingTransaction
from backend.models.service_execution_models import ServiceExecutionOwnership
from backend.services.agent_team.sandbox_client import SandboxExecutionRunner
from backend.services.agent_team.workspace_service import AgentTeamWorkspaceService
from backend.services.billing_context import bind_billing_context
from backend.services.billing_service import BillingService
from backend.services.opencode_acp_contract import (
    OpenCodeAdapter,
    OpenCodeError,
    OpenCodeLaunch,
)
from backend.services.opencode_deployment import app_opencode_enrollment
from backend.services.opencode_provider_relay import OpenCodeProviderCall
from backend.services.service_execution_capacity import ExecutionOwnership
from sandboxer.src.sakura_ai_sandboxer.opencode_profile import (
    OPENCODE_RELAY_MODEL,
    OpenCodeProviderRelay,
)
from tests.test_opencode_provider_relay import _CONTEXT, _price, _route, _Stream
from tests.test_opencode_provider_relay import sql_runtime as runtime_fixture

sql_runtime = runtime_fixture

_IMAGE = os.getenv("SAKURA_OPENCODE_MANAGED_FIXTURE_IMAGE")
_PROMPT = "Read the sample symbol."
_IDLE = 8.0
_ENDPOINT = OpenCodeProviderRelay(7445, 8192, 1024)


class _NativeProcess:
    def __init__(self, launch, socket_dir: Path, container: str):
        self.isolation_id = launch.isolation_id
        self._process = asyncio.create_task(
            asyncio.create_subprocess_exec(
                "docker",
                "run",
                "--pull=never",
                "--rm",
                "-i",
                f"--name={container}",
                "--network=none",
                "--read-only",
                "--user=65532:65532",
                "--cap-drop=ALL",
                "--security-opt=no-new-privileges:true",
                "--no-healthcheck",
                "--log-driver=none",
                "--memory=768m",
                "--memory-swap=768m",
                "--pids-limit=128",
                "--workdir=/workspace",
                "--tmpfs=/tmp:rw,nosuid,nodev,noexec,mode=1777,size=64m",
                "--tmpfs=/home/agent:rw,nosuid,nodev,noexec,uid=65532,gid=65532,mode=0700,size=64m",
                f"--mount=type=bind,src={socket_dir},dst=/run/sakura-provider,readonly,bind-recursive=disabled",
                "--env",
                f"SAKURA_PROVIDER_READ_IDLE_MS={int(_IDLE * 1000)}",
                "--entrypoint=/usr/local/bin/sakura-provider-launcher",
                _IMAGE,
                "opencode",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                limit=256 * 1024,
            )
        )
        self.methods = []
        self.response_keys = {}
        self.exit_code = None

    async def send(self, frame):
        process = await self._process
        self.methods.append(frame["method"])
        process.stdin.write(json.dumps(frame).encode() + b"\n")
        await process.stdin.drain()

    async def receive(self):
        process = await self._process
        line = await process.stdout.readline()
        if not line:
            self.exit_code = await process.wait()
            return None
        frame = json.loads(line)
        if "result" in frame:
            self.response_keys[self.methods[-1]] = set(frame["result"])
        return frame

    async def aclose(self):
        process = await self._process
        process.stdin.close()
        await asyncio.wait_for(process.wait(), timeout=10)


@pytest.mark.skipif(
    not _IMAGE
    or sys.platform != "linux"
    or getattr(os, "geteuid", lambda: -1)() != 0
    or not shutil.which("docker"),
    reason="Set a pinned local OpenCode managed image ID and run on Linux as root",
)
@pytest.mark.asyncio
async def test_managed_opencode_launcher_streams_through_durable_app_meter(sql_runtime):
    assert re.fullmatch(r"sha256:[a-f0-9]{64}", _IMAGE)
    release = await asyncio.to_thread(
        subprocess.check_output,
        [
            "docker",
            "image",
            "inspect",
            "--format",
            '{{index .Config.Labels "org.opencontainers.image.version"}}',
            _IMAGE,
        ],
        text=True,
        timeout=10,
    )
    assert release.strip() == "1.19.6"
    factory, engine, _ = sql_runtime
    candidate = _route()
    await _price(factory, candidate)
    sent = []

    def upstream(request):
        value = json.loads(request.content)
        assert value["model"] == candidate.model.model_id
        assert any(
            message["role"] == "user" and message["content"] == _PROMPT
            for message in value["messages"]
        )
        with Session(engine) as db:
            attempt = db.scalars(select(BillingCallAttempt)).one()
            assert attempt.state == "started"
            assert attempt.account_id == candidate.account_id
        sent.append(request.url.path)
        return httpx.Response(
            200,
            stream=_Stream(True),
            headers={"content-type": "text/event-stream"},
        )

    async def live():
        return True

    identity = uuid4()
    call = OpenCodeProviderCall(
        candidate,
        invocation_id=identity,
        billing=_CONTEXT,
        check_live=live,
        cancel_event=asyncio.Event(),
        read_idle=_IDLE,
    )
    container = f"sakura-opencode-managed-{identity.hex[:12]}"
    with TemporaryDirectory(prefix="s745-oc-managed-", dir="/tmp") as directory:
        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:

            async def stream(body):
                queue = asyncio.Queue()

                async def produce():
                    try:
                        await call.run(
                            body,
                            client=client,
                            emit=queue.put,
                            emit_read_progress=lambda: queue.put(
                                PROVIDER_READ_PROGRESS_FRAME
                            ),
                        )
                    finally:
                        await queue.put(None)

                task = asyncio.create_task(produce())
                try:
                    while (frame := await queue.get()) is not None:
                        yield frame
                    await task
                finally:
                    if not task.done():
                        task.cancel()
                    with suppress(asyncio.CancelledError):
                        await task

            class Transport:
                def open(self, launch):
                    process = _NativeProcess(launch, relay.directory, container)
                    wires.append(process)
                    return process

            wires = []
            profile = OpenCodeLaunch(identity, OPENCODE_RELAY_MODEL, _ENDPOINT)
            environment = profile.trusted_environment()
            with bind_billing_context(_CONTEXT):
                relay = await ProviderSocket.open(
                    Path(directory),
                    ProviderSocketBinding(
                        "managed-" + identity.hex,
                        "selected",
                        stream,
                        _IDLE,
                        opencode_profile=environment[
                            "OPENCODE_CONFIG_CONTENT"
                        ].encode(),
                    ),
                    uid=65532,
                    gid=65532,
                    read_idle=_IDLE,
                    max_response_bytes=1 << 20,
                )
                try:
                    adapter = OpenCodeAdapter(
                        Transport(),
                        isolation_id=identity,
                        model=OPENCODE_RELAY_MODEL,
                        read_idle_seconds=_IDLE,
                        provider_relay=_ENDPOINT,
                    )
                    output = []
                    async with asyncio.timeout(35):
                        result = await adapter.run(
                            _PROMPT, cancel_event=asyncio.Event(), on_text=output.append
                        )
                except Exception as error:
                    for wire in wires:
                        error.add_note(
                            f"Managed OpenCode exit={wire.exit_code}, ACP methods={wire.methods}"
                        )
                    raise
                finally:
                    await asyncio.to_thread(
                        subprocess.run,
                        ["docker", "rm", "--force", container],
                        timeout=10,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        check=False,
                    )
                    await relay.close(asyncio.get_running_loop().time() + 4)
    assert result.text == "".join(output) == "Symbol found"
    assert result.stop_reason == "end_turn"
    assert len(sent) == 1
    (wire,) = wires
    assert wire.methods == [
        "initialize",
        "session/new",
        "session/prompt",
        "session/load",
    ]
    assert "userMessageId" not in wire.response_keys["session/prompt"]
    async with factory() as db:
        await BillingService(db).finish_operation(_CONTEXT.operation_id, "completed")
        await db.commit()
    with Session(engine) as db:
        attempt = db.scalars(select(BillingCallAttempt)).one()
        usage = db.scalars(select(AIUsageRecord)).one()
        debit = db.scalars(
            select(BillingTransaction).where(
                BillingTransaction.operation_id == _CONTEXT.operation_id,
                BillingTransaction.kind == "consumption",
            )
        ).one()
        assert attempt.call_id == usage.actual_call_id == call.call_id
        assert attempt.state == "usage_known"
        assert usage.usage_complete and (usage.input_tokens, usage.output_tokens) == (
            19,
            5,
        )
        assert debit.delta_units == -8_800


@pytest.mark.skipif(
    not _IMAGE
    or sys.platform != "linux"
    or getattr(os, "geteuid", lambda: -1)() != 0
    or not shutil.which("docker"),
    reason="Set a pinned local OpenCode managed image ID and run on Linux as root",
)
@pytest.mark.asyncio
async def test_enrolled_opencode_turn_uses_the_deployment_factories(sql_runtime):
    assert re.fullmatch(r"sha256:[a-f0-9]{64}", _IMAGE)
    factory, engine, _ = sql_runtime
    candidate = _route()
    await _price(factory, candidate)
    sent = []

    def upstream(request):
        sent.append(json.loads(request.content))
        with Session(engine) as db:
            assert db.scalars(select(BillingCallAttempt)).one().state == "started"
        return httpx.Response(
            200,
            stream=_Stream(True),
            headers={"content-type": "text/event-stream"},
        )

    owner = ExecutionOwnership(
        uuid4().hex,
        _CONTEXT.operation_id,
        "agent",
        uuid4().hex,
        60,
    )
    with TemporaryDirectory(prefix="s745-oc-reg-", dir="/tmp") as directory:
        root = Path(directory)
        workspaces = root / "workspaces"
        workspace = workspaces / "owner" / "repo" / "task"
        workspace.mkdir(parents=True)
        runtime = root / "daemon"
        runtime.mkdir(mode=0o750)
        authority = runtime / "opencode-authority"
        authority.mkdir(mode=0o750)
        os.chown(runtime, 0, 9473)
        os.chown(authority, 0, 9473)
        runtime.chmod(0o750)
        authority.chmod(0o750)
        manifest = runtime / "opencode-enrollment.json"
        manifest.write_text(
            json.dumps(
                {
                    "schema": "sakura-opencode-acp-v1",
                    "release": "1.19.6",
                    "image_digest": _IMAGE,
                    "app_uid": 0,
                    "app_gid": os.getegid(),
                    "daemon_uid": 0,
                    "daemon_gid": os.getegid(),
                    "socket_group": 9473,
                    "model_id": candidate.model.model_id,
                }
            )
        )
        os.chown(manifest, 0, 9473)
        manifest.chmod(0o640)
        socket = runtime / "control.sock"
        config = SandboxdConfig(
            socket_path=str(socket),
            socket_owner=0,
            socket_group=9473,
            workspace_root=str(workspaces),
            runtime_name="docker",
            runner_image_digest="sha256:" + "d" * 64,
            instance_id=f"opencode-fixture-{uuid4().hex[:12]}",
        )
        runner = SandboxExecutionRunner(
            str(workspace),
            AgentTeamWorkspaceService(workspaces),
            socket_path=str(socket),
            socket_root=str(runtime),
            deploy_mode="source",
            expected_runtime="docker",
            expected_instance_id=config.instance_id,
            expected_workspace_root=str(workspaces),
            expected_runner_image_digest=config.runner_image_digest,
            timeout_seconds=8,
            cleanup_margin_seconds=10,
            request_timeout_seconds=22,
        )
        async with factory() as db:
            db.add(
                AgentTeamTask(
                    id=_CONTEXT.source["agent_task_id"],
                    source_type="manual",
                    title="Isolated OpenCode integration",
                    repo_full_name="owner/repo",
                    repo_owner="owner",
                    repo_name="repo",
                    workspace_path=str(workspace),
                    status="iterating",
                    execution_round=1,
                    billing_operation_id=owner.operation_id,
                )
            )
            db.add(
                ServiceExecutionOwnership(
                    token=owner.token,
                    owner_id=owner.owner_id,
                    operation_id=owner.operation_id,
                    user_id=_CONTEXT.user_id,
                    state="running",
                    feature="agent",
                    expires_at=now_utc() + timedelta(minutes=3),
                )
            )
            await db.commit()
        listener = _bind_secure_socket(config, socket)
        daemon = uvicorn.Server(
            uvicorn.Config(
                create_deployment_app(config),
                log_level="error",
                timeout_graceful_shutdown=12,
                access_log=False,
            )
        )
        server = asyncio.create_task(daemon.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(15):
                while not daemon.started:
                    if server.done():
                        await server
                        pytest.fail("OpenCode sandboxd exited before it was ready")
                    await asyncio.sleep(0.025)
            async with (
                app_opencode_enrollment(str(socket)) as enrollment,
                httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client,
            ):
                assert enrollment is not None
                with bind_billing_context(_CONTEXT):
                    control = enrollment.create_control(
                        runner,
                        task_id=_CONTEXT.source["agent_task_id"],
                        execution_round=1,
                        owner=owner,
                        candidate=candidate,
                        read_idle=_IDLE,
                        session_factory=factory,
                    )
                    output = []
                    async with asyncio.timeout(45):
                        result = await control.run(
                            _PROMPT,
                            provider_client=client,
                            cancel_event=asyncio.Event(),
                            on_text=output.append,
                        )
                    with pytest.raises(
                        OpenCodeError, match="opencode_managed_turn_already_started"
                    ):
                        await control.run(
                            _PROMPT,
                            provider_client=client,
                            cancel_event=asyncio.Event(),
                        )
                assert result.text == "".join(output) == "Symbol found"
                assert result.stop_reason == "end_turn"
            assert not list((runtime / "provider").iterdir())
        finally:
            daemon.should_exit = True
            await asyncio.wait_for(server, 15)
            listener.close()
    assert len(sent) == 1 and sent[0]["model"] == candidate.model.model_id
    async with factory() as db:
        await BillingService(db).finish_operation(_CONTEXT.operation_id, "completed")
        await db.commit()
    with Session(engine) as db:
        attempt = db.scalars(select(BillingCallAttempt)).one()
        usage = db.scalars(select(AIUsageRecord)).one()
        debit = db.scalars(
            select(BillingTransaction).where(
                BillingTransaction.operation_id == _CONTEXT.operation_id,
                BillingTransaction.kind == "consumption",
            )
        ).one()
        assert attempt.state == "usage_known"
        assert usage.usage_complete and (usage.input_tokens, usage.output_tokens) == (
            19,
            5,
        )
        assert debit.delta_units == -8_800
