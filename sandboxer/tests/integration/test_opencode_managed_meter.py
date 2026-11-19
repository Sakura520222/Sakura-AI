"""Opt-in Linux proof of the production OpenCode launcher and App metering."""

import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
from contextlib import suppress
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import httpx
import pytest
from sakura_ai_sandboxer.provider_socket import (
    PROVIDER_READ_PROGRESS_FRAME,
    ProviderSocket,
    ProviderSocketBinding,
)
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.models.ai_usage_models import AIUsageRecord
from backend.models.billing_models import BillingCallAttempt, BillingTransaction
from backend.services.billing_context import bind_billing_context
from backend.services.billing_service import BillingService
from backend.services.opencode_acp_contract import (
    OPENCODE_RELAY_MODEL,
    OpenCodeAdapter,
    OpenCodeLaunch,
    OpenCodeProviderRelay,
)
from backend.services.opencode_provider_relay import OpenCodeProviderCall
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
