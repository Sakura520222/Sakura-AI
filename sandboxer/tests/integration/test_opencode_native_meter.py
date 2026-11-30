"""Opt-in native OpenCode ACP and account billing against synthetic SSE."""

import asyncio
import json
import os
import re
import shutil
import socket
import stat
import struct
import subprocess
import sys
import tempfile
from contextlib import suppress
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.models.ai_usage_models import AIUsageRecord
from backend.models.billing_models import (
    BillingCallAttempt,
    BillingTransaction,
    BillingUsageCharge,
)
from backend.services.billing_context import bind_billing_context
from backend.services.billing_service import BillingService
from backend.services.opencode_acp_contract import OpenCodeAdapter
from backend.services.opencode_provider_relay import OpenCodeProviderCall
from sandboxer.scripts.build_opencode_runner import ASSETS
from sandboxer.scripts.runner_asset import (
    copy_verified_asset,
    extract_executable,
    validate_elf_architecture,
)
from sandboxer.src.sakura_ai_sandboxer.opencode_profile import (
    OPENCODE_RELAY_MODEL,
    OpenCodeProviderRelay,
)
from sandboxer.tests import opencode_native_meter_fixture as loopback
from tests.test_opencode_provider_relay import _CONTEXT, _price, _route, _Stream
from tests.test_opencode_provider_relay import sql_runtime as runtime_fixture

sql_runtime = runtime_fixture

_IMAGE = os.getenv("SAKURA_OPENCODE_METER_FIXTURE_IMAGE")
_ASSET = os.getenv("SAKURA_OPENCODE_METER_FIXTURE_ASSET")
_PROMPT = "Read the local fixture symbol."
_ANSWER = "Symbol found"


@pytest.mark.asyncio
async def test_fixture_relay_forwards_only_the_exact_loopback_body():
    prefix = (
        b"POST /v1/chat/completions HTTP/1.1\r\n"
        + f"Host: 127.0.0.1:{loopback.PORT}\r\n".encode()
        + b"Content-Type: application/json\r\nContent-Length: 2\r\n"
    )

    async def request(headers):
        reader = asyncio.StreamReader()
        reader.feed_data(prefix + headers + b"\r\n{}")
        reader.feed_eof()
        return await loopback.read_loopback_request(reader)

    assert await request(b"Authorization: Bearer sakura-loopback\r\n") == b"{}"
    with pytest.raises(ValueError, match="fixture request"):
        await request(b"Authorization: Bearer rejected\r\n")
    with pytest.raises(ValueError, match="fixture request"):
        await request(b"Transfer-Encoding: chunked\r\n")


class _SocketProvider:
    def __init__(self, path, call, client):
        self.path = path
        self.call = call
        self.client = client
        self.requests = []
        self.stage = None
        self.accepted = asyncio.Event()

    async def serve(self, reader, writer):
        wrote = False
        try:
            self.stage = "peer_identity"
            peer = writer.get_extra_info("socket")
            _, uid, gid = struct.unpack(
                "3i", peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
            )
            meta = self.path.lstat()
            assert (uid, gid) == (65532, 65532)
            assert (meta.st_uid, meta.st_gid) == (0, 65532)
            assert stat.S_ISSOCK(meta.st_mode) and stat.S_IMODE(meta.st_mode) == 0o660
            self.stage = "model_envelope"
            async with asyncio.timeout(8):
                count = struct.unpack("!I", await reader.readexactly(4))[0]
                assert 0 < count <= loopback.MAX_REQUEST_BYTES
                data = json.loads(await reader.readexactly(count))
            assert not self.requests
            assert data.keys() == {
                "model",
                "messages",
                "stream",
                "max_tokens",
                "stream_options",
            }
            self.requests.append(data)

            async def emit(frame):
                nonlocal wrote
                if not wrote:
                    writer.write(
                        b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n"
                    )
                    wrote = True
                writer.write(frame)
                await writer.drain()

            self.stage = "metered_provider"
            await self.call.run(data, client=self.client, emit=emit)
            self.stage = "complete"
            self.accepted.set()
        except Exception as error:
            detail = str(error)
            if re.fullmatch(r"opencode_[a-z_]+", detail):
                self.stage = f"{self.stage}_{detail}"
            if not wrote:
                writer.write(
                    b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                )
                with suppress(OSError):
                    await writer.drain()
        finally:
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()


class _NativeWire:
    def __init__(self, transport, launch):
        self.isolation_id = launch.isolation_id
        self.methods = []
        self.prompt_finished = None
        self.reload_history = {}
        self.stages = []
        self.exit_status = None
        self._process = asyncio.create_task(transport.start(launch))
        self._diagnostics = asyncio.create_task(self._collect_diagnostics())

    async def _collect_diagnostics(self):
        try:
            process = await self._process
        except OSError:
            self.stages.append("docker_spawn_failed")
            return
        async for line in process.stderr:
            if len(self.stages) >= 16 or not line.startswith(
                loopback.DIAGNOSTIC_PREFIX
            ):
                continue
            label = line.removeprefix(loopback.DIAGNOSTIC_PREFIX).strip()
            if re.fullmatch(rb"(?:[a-z_]{3,40}|native_exit_-?[0-9]{1,3})", label):
                self.stages.append(label.decode("ascii"))

    async def send(self, frame):
        process = await self._process
        self.methods.append(frame["method"])
        process.stdin.write(json.dumps(frame).encode() + b"\n")
        await process.stdin.drain()

    async def receive(self):
        process = await self._process
        line = await process.stdout.readline()
        if not line:
            return None
        frame = json.loads(line)
        if self.methods[-1] == "session/prompt" and isinstance(
            frame.get("result"), dict
        ):
            self.prompt_finished = frame["result"]
        if (
            self.methods[-1] == "session/load"
            and frame.get("method") == "session/update"
        ):
            update = frame["params"]["update"]
            kind = update["sessionUpdate"]
            if kind in {"user_message_chunk", "agent_message_chunk"}:
                key = kind, update["messageId"]
                self.reload_history.setdefault(key, []).append(
                    update["content"]["text"]
                )
        return frame

    async def aclose(self):
        process = await self._process
        process.stdin.close()
        try:
            self.exit_status = await asyncio.wait_for(process.wait(), 5)
        finally:
            await asyncio.wait_for(self._diagnostics, 5)


class _NativeTransport:
    def __init__(self, stage, socket_dir, workspace, container):
        self.stage = stage
        self.socket_dir = socket_dir
        self.workspace = workspace
        self.container = container
        self.wires = []

    def open(self, launch):
        wire = _NativeWire(self, launch)
        self.wires.append(wire)
        return wire

    async def start(self, launch):
        environment = {
            "HOME": "/tmp/home",
            "XDG_CONFIG_HOME": "/tmp/home/config",
            "XDG_DATA_HOME": "/tmp/home/data",
            "XDG_STATE_HOME": "/tmp/home/state",
            "XDG_CACHE_HOME": "/tmp/home/cache",
        } | launch.trusted_environment()
        env = [
            arg
            for key, value in environment.items()
            for arg in ("--env", f"{key}={value}")
        ]
        return await asyncio.create_subprocess_exec(
            "docker",
            "run",
            "--pull=never",
            "--rm",
            "-i",
            f"--name={self.container}",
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
            "--tmpfs=/tmp:rw,noexec,nosuid,nodev,mode=1777,size=64m",
            f"--mount=type=bind,src={self.stage},dst=/fixture,readonly,bind-recursive=disabled",
            f"--mount=type=bind,src={self.socket_dir},dst=/fixture-provider,readonly,bind-recursive=disabled",
            f"--mount=type=bind,src={self.workspace},dst=/workspace,readonly,bind-recursive=disabled",
            *env,
            "--entrypoint=/opt/venv/bin/python",
            _IMAGE,
            "-I",
            "-B",
            "/fixture/relay.py",
            *launch.argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=256 * 1024,
        )


def _stage_release(stage):
    assert re.fullmatch(r"sha256:[a-f0-9]{64}", _IMAGE)
    platform = subprocess.check_output(
        ["docker", "image", "inspect", "--format={{.Os}}/{{.Architecture}}", _IMAGE],
        text=True,
        timeout=10,
    ).strip()
    release = ASSETS[platform]
    archive = stage.parent / "verified-asset"
    binary = stage / "opencode"
    helper = stage / "relay.py"
    copy_verified_asset(Path(_ASSET), archive, release)
    extract_executable(archive, binary, release)
    validate_elf_architecture(binary, release.elf_machine)
    shutil.copyfile(loopback.__file__, helper)
    binary.chmod(0o555)
    helper.chmod(0o444)


@pytest.mark.skipif(
    not _IMAGE
    or not _ASSET
    or sys.platform != "linux"
    or getattr(os, "geteuid", lambda: -1)() != 0
    or not shutil.which("docker"),
    reason="Set a local Sakura App image ID and the pinned OpenCode Linux asset, then run as root",
)
@pytest.mark.asyncio
async def test_pinned_opencode_stream_meters_one_call_and_verifies_loaded_history(
    sql_runtime,
):
    factory, engine, _ = sql_runtime
    candidate = _route()
    await _price(factory, candidate)
    sends = 0

    def upstream(request):
        nonlocal sends
        sends += 1
        body = json.loads(request.content)
        assert body["model"] == candidate.model.model_id
        assert any(
            message["role"] == "user" and message["content"] == _PROMPT
            for message in body["messages"]
        )
        assert body["stream_options"] == {"include_usage": True}
        with Session(engine) as db:
            attempt = db.scalars(select(BillingCallAttempt)).one()
            assert (
                attempt.account_id == candidate.account_id
                and attempt.state == "started"
            )
        return httpx.Response(
            200,
            stream=_Stream(True),
            headers={"Content-Type": "text/event-stream"},
        )

    async def live():
        return True

    container = f"sakura-opencode-meter-{uuid4().hex[:16]}"
    with tempfile.TemporaryDirectory(prefix="s745-oc-meter-", dir="/tmp") as path:
        root = Path(path)
        stage, socket_dir, workspace = (
            root / "stage",
            root / "socket",
            root / "workspace",
        )
        for directory in (stage, workspace):
            directory.mkdir()
            directory.chmod(0o755)
        socket_dir.mkdir(mode=0o710)
        os.chown(socket_dir, 0, 65532)
        socket_dir.chmod(0o710)
        await asyncio.to_thread(_stage_release, stage)
        endpoint = socket_dir / loopback.ENDPOINT.name
        cancel = asyncio.Event()
        identity = uuid4()
        transport = _NativeTransport(stage, socket_dir, workspace, container)
        call = OpenCodeProviderCall(
            candidate,
            invocation_id=identity,
            billing=_CONTEXT,
            check_live=live,
            cancel_event=cancel,
            read_idle=8,
        )
        adapter = OpenCodeAdapter(
            transport,
            isolation_id=identity,
            model=OPENCODE_RELAY_MODEL,
            read_idle_seconds=8,
            provider_relay=OpenCodeProviderRelay(loopback.PORT, 8192, 1024),
        )
        output = []
        with bind_billing_context(_CONTEXT):
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(upstream)
            ) as client:
                provider = _SocketProvider(endpoint, call, client)
                server = await asyncio.start_unix_server(provider.serve, str(endpoint))
                async with server:
                    os.chown(endpoint, 0, 65532)
                    endpoint.chmod(0o660)
                    try:
                        async with asyncio.timeout(35):
                            result = await adapter.run(
                                _PROMPT,
                                on_text=output.append,
                                cancel_event=cancel,
                            )
                            await provider.accepted.wait()
                    except Exception as error:
                        error.add_note(f"fixture socket stage: {provider.stage}")
                        if transport.wires:
                            wire = transport.wires[0]
                            error.add_note(
                                f"fixture ACP methods: {wire.methods}; "
                                f"guest stages: {wire.stages}; Docker exit: {wire.exit_status}"
                            )
                        raise
                    finally:
                        cancel.set()
                        await asyncio.to_thread(
                            subprocess.run,
                            ["docker", "rm", "--force", container],
                            timeout=10,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            check=False,
                        )
    assert result.stop_reason == "end_turn" and result.text == _ANSWER
    assert "".join(output) == _ANSWER
    assert len(provider.requests) == sends == 1 and provider.stage == "complete"
    (wire,) = transport.wires
    assert wire.methods == [
        "initialize",
        "session/new",
        "session/prompt",
        "session/load",
    ]
    assert wire.prompt_finished["stopReason"] == "end_turn"
    assert "userMessageId" not in wire.prompt_finished
    assert [
        (kind, "".join(parts)) for (kind, _), parts in wire.reload_history.items()
    ] == [
        ("user_message_chunk", _PROMPT),
        ("agent_message_chunk", _ANSWER),
    ]
    assert len({identity for _, identity in wire.reload_history}) == 2
    async with factory() as db:
        await BillingService(db).finish_operation(_CONTEXT.operation_id, "completed")
        await db.commit()
    with Session(engine) as db:
        attempt = db.scalars(select(BillingCallAttempt)).one()
        usage = db.scalars(select(AIUsageRecord)).one()
        charge = db.scalars(select(BillingUsageCharge)).one()
        debit = db.scalars(
            select(BillingTransaction).where(
                BillingTransaction.operation_id == _CONTEXT.operation_id,
                BillingTransaction.kind == "consumption",
            )
        ).one()
        assert (
            attempt.state == "usage_known"
            and attempt.call_id == usage.actual_call_id == call.call_id
        )
        assert usage.usage_complete and (usage.input_tokens, usage.output_tokens) == (
            19,
            5,
        )
        assert (
            usage.account_id == candidate.account_id
            and charge.usage_record_key == usage.record_key
        )
        assert charge.price_profile_id == attempt.price_profile_id
        assert debit.delta_units == -8_800 and debit.snapshot["usage_charges"] == [
            charge.id
        ]
