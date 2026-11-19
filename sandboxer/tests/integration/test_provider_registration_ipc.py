"""Linux fixture crossing two unprivileged processes and two Unix sockets.

No Docker, vendor process, credentials, upstream network or production state is used.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

import httpx
import pytest

_APP_UID = 65530
_DAEMON_UID = 65531
_GROUP = 65529
_IMAGE = "sha256:" + "a" * 64
_MODEL = "fixture-text-model"
_BASE = "/v1/runtime-sessions"
_INPUT = {
    "model": _MODEL,
    "input": [
        {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "fixture"}],
        }
    ],
    "instructions": "Return fixture text.",
    "stream": True,
    "store": False,
    "tools": [],
}
_REPO = Path(__file__).resolve().parents[3]


async def _authority_process(root):
    from backend.services.codex_registration_authority import CodexRegistrationAuthority

    authority = CodexRegistrationAuthority()
    grants = {}
    alive = {}

    async with authority.serve(
        root / "authority", daemon_uid=_DAEMON_UID, daemon_gid=_GROUP
    ):
        print("ready", flush=True)
        while line := await asyncio.to_thread(sys.stdin.buffer.readline):
            command = json.loads(line)
            action = command["action"]
            if action == "exit":
                return
            key = command["request_id"]
            if action == "issue":
                alive[key] = True

                async def check_live(request_id=key):
                    return alive.get(request_id, False)

                grants[key] = authority.issue(command["scope"], check_live)
                print("issued", flush=True)
            elif action == "expire":
                alive[key] = False
                print("expired", flush=True)
            elif action == "revoke":
                authority.revoke(grants[key])
                print("revoked", flush=True)


async def _daemon_process(root):
    import uvicorn
    from sakura_ai_sandboxer.app import create_app
    from sakura_ai_sandboxer.config import SandboxdConfig
    from sakura_ai_sandboxer.provider_registration_ipc import UnixProviderAuthorizer
    from sakura_ai_sandboxer.runtime import FakeRuntimeAdapter
    from sakura_ai_sandboxer.server import (
        _bind_secure_socket,
        validate_socket_filesystem,
    )

    class Channel:
        def __init__(self):
            self.messages = asyncio.Queue()

        async def send_line(self, data):
            raise AssertionError("fixture starts no real Codex RPC")

        async def receive_line(self, maximum_bytes, *, on_progress):
            result = await self.messages.get()
            on_progress()
            return result

    class Runtime(FakeRuntimeAdapter):
        def __init__(self):
            super().__init__()
            self.children = {}

        async def open_backend(self, launch, *, cancel_event, deadline):
            channel = Channel()

            async def native_fixture():
                frames = []
                async for line in launch.provider_binding.open_metered_stream(_INPUT):
                    if line.startswith(b"data: "):
                        frames.append(line[6:])
                await channel.messages.put(
                    json.dumps({"native_frame_count": len(frames)}).encode() + b"\n"
                )

            self.children[launch.request_id] = asyncio.create_task(native_fixture())
            return channel

        async def cancel(self, request_id, *, deadline):
            child = self.children.pop(request_id, None)
            if child is not None:
                child.cancel()
                await asyncio.gather(child, return_exceptions=True)
            (root / "daemon" / "retired").write_text(request_id, encoding="ascii")

    config = SandboxdConfig(
        socket_path=str(root / "daemon" / "control.sock"),
        socket_owner=_DAEMON_UID,
        socket_group=_GROUP,
        workspace_root=str(root / "workspace"),
        runner_image_digest=_IMAGE,
        cleanup_margin_seconds=2,
    )
    authority = UnixProviderAuthorizer(
        root / "authority", app_uid=_APP_UID, app_gid=_GROUP
    )
    app = create_app(
        config,
        runtime=Runtime(),
        managed_models=frozenset({_MODEL}),
        authorize_provider_registration=authority,
    )
    _, path = validate_socket_filesystem(config)
    listener = _bind_secure_socket(config, path)
    try:
        server = uvicorn.Server(
            uvicorn.Config(
                app,
                log_level="error",
                access_log=False,
                timeout_graceful_shutdown=2,
            )
        )
        print("ready", flush=True)
        await server.serve(sockets=[listener])
    finally:
        listener.close()
        path.unlink(missing_ok=True)


async def _child(mode, root, uid):
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        str(Path(__file__).resolve()),
        mode,
        str(root),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env={
            "PATH": "/usr/bin:/bin",
            "PYTHONPATH": os.pathsep.join(
                (str(_REPO), str(_REPO / "sandboxer" / "src"))
            ),
            "PYTHONDONTWRITEBYTECODE": "1",
            "HOME": str(root / "empty-home"),
        },
        user=uid,
        group=_GROUP,
        extra_groups=[],
    )
    try:
        ready = await asyncio.wait_for(child.stdout.readline(), 10)
        if ready != b"ready\n":
            failure = await asyncio.wait_for(child.stderr.read(4096), 5)
            raise RuntimeError(
                f"isolated {mode} fixture failed: {failure.decode(errors='replace')}"
            )
    except BaseException:
        if child.returncode is None:
            child.kill()
            await child.wait()
        raise
    return child


async def _command(child, **message):
    child.stdin.write(json.dumps(message).encode() + b"\n")
    await child.stdin.drain()
    return (await asyncio.wait_for(child.stdout.readline(), 5)).strip()


async def _wait_http(client):
    async with asyncio.timeout(8):
        while True:
            try:
                if (await client.get("/v1/health")).status_code == 200:
                    return
            except httpx.TransportError:
                pass
            await asyncio.sleep(0.02)


async def _ready(client, uri, headers):
    async with asyncio.timeout(3):
        while True:
            response = await client.get(f"{uri}/provider/request", headers=headers)
            assert response.status_code == 200
            value = response.json()["data"]
            if value["state"] == "ready":
                return value
            await asyncio.sleep(0.008)


@pytest.mark.skipif(
    sys.platform != "linux" or getattr(os, "geteuid", lambda: -1)() != 0,
    reason="Linux supervisor must start distinct unprivileged App/daemon fixture UIDs",
)
@pytest.mark.asyncio
async def test_real_unix_registration_revocation_and_replay_boundaries():
    from sakura_ai_sandboxer.docker_runtime import _workspace_key_for_relative_identity

    with tempfile.TemporaryDirectory(prefix="s745-ripc-", dir="/tmp") as temp:
        root = Path(temp)
        root.chmod(0o755)
        for name, owner in (("authority", _APP_UID), ("daemon", _DAEMON_UID)):
            path = root / name
            path.mkdir(mode=0o750)
            os.chown(path, owner, _GROUP)
        (root / "workspace" / "owner" / "repo" / "task").mkdir(parents=True, mode=0o755)
        (root / "empty-home").mkdir(mode=0o755)
        app = daemon = None
        scope = {
            "backend": "codex_app_server",
            "request_id": "registration-fixture",
            "workspace_key": _workspace_key_for_relative_identity("owner/repo/task"),
            "task_id": 24,
            "execution_round": 5,
            "lease_fingerprint": "d" * 64,
            "image_digest": _IMAGE,
            "model_id": _MODEL,
            "read_idle_seconds": 1.0,
        }
        try:
            app = await _child("authority", root, _APP_UID)
            daemon = await _child("daemon", root, _DAEMON_UID)
            assert app.pid != daemon.pid
            async with httpx.AsyncClient(
                transport=httpx.AsyncHTTPTransport(
                    uds=str(root / "daemon" / "control.sock")
                ),
                base_url="http://sandboxd",
                timeout=4,
            ) as control:
                await _wait_http(control)
                refused = await control.post(f"{_BASE}/registered", json=scope)
                assert refused.status_code == 403
                assert (
                    await _command(
                        app, action="issue", request_id=scope["request_id"], scope=scope
                    )
                    == b"issued"
                )

                # Even root cannot impersonate the explicitly expected peer
                # on this listener. The native kernel credential wins.
                entry = root / "authority" / "codex-registration.sock"
                peer_reader, peer_writer = await asyncio.open_unix_connection(entry)
                peer_writer.write(json.dumps({"v": 1, "scope": scope}).encode() + b"\n")
                try:
                    await peer_writer.drain()
                    assert await peer_reader.read(16) == b""
                except ConnectionResetError:
                    pass
                finally:
                    peer_writer.close()

                assert (
                    await control.post(
                        f"{_BASE}/registered", json={**scope, "execution_round": 6}
                    )
                ).status_code == 403
                admitted = await control.post(f"{_BASE}/registered", json=scope)
                assert admitted.status_code == 201
                data = admitted.json()["data"]
                headers = {"x-sakura-session-token": data["session_token"]}
                uri = f"{_BASE}/{data['request_id']}"
                request = await _ready(control, uri, headers)
                assert request["payload"] == _INPUT and request["next_sequence"] == 0
                assert (
                    await control.get(f"{uri}/provider/request", headers=headers)
                ).json()["data"] == request
                assert (await control.get(f"{uri}/provider/status")).status_code == 403
                frame = {
                    "call_id": request["call_id"],
                    "sequence": 0,
                    "kind": "event",
                    "event": {
                        "type": "response.created",
                        "response": {"id": "fixture-response", "model": _MODEL},
                    },
                }
                assert (
                    await control.post(
                        f"{uri}/provider/frame", json=frame, headers=headers
                    )
                ).json()["data"]["state"] == "accepted"
                assert (
                    await control.post(
                        f"{uri}/provider/frame", json=frame, headers=headers
                    )
                ).json()["data"]["state"] == "accepted"
                assert (
                    await _command(app, action="expire", request_id=scope["request_id"])
                    == b"expired"
                )
                assert (
                    await control.get(f"{uri}/provider/status", headers=headers)
                ).status_code == 403
                assert (
                    await control.post(f"{uri}/cancel", headers=headers)
                ).status_code == 200
                assert (
                    await _command(app, action="revoke", request_id=scope["request_id"])
                    == b"revoked"
                )
                assert (
                    await _command(
                        app, action="issue", request_id=scope["request_id"], scope=scope
                    )
                    == b"issued"
                )
                assert (
                    await control.post(f"{_BASE}/registered", json=scope)
                ).status_code == 409

                next_scope = {
                    **scope,
                    "request_id": "another-fixture",
                    "execution_round": 7,
                }
                assert (
                    await _command(
                        app,
                        action="issue",
                        request_id=next_scope["request_id"],
                        scope=next_scope,
                    )
                    == b"issued"
                )
                next_open = await control.post(f"{_BASE}/registered", json=next_scope)
                assert next_open.status_code == 201
                second = next_open.json()["data"]
                next_uri = f"{_BASE}/{second['request_id']}"
                next_headers = {"x-sakura-session-token": second["session_token"]}
                next_request = await _ready(control, next_uri, next_headers)
                assert next_request["call_id"] != request["call_id"]
                created = {**frame, "call_id": next_request["call_id"]}
                completed = {
                    **created,
                    "sequence": 1,
                    "event": {
                        "type": "response.completed",
                        "response": {
                            "id": "fixture-response",
                            "model": _MODEL,
                            "status": "completed",
                        },
                    },
                }
                terminal = {
                    "call_id": next_request["call_id"],
                    "sequence": 2,
                    "kind": "completed",
                }
                for event in (created, completed, terminal):
                    async with asyncio.timeout(3):
                        while True:
                            wrote = await control.post(
                                f"{next_uri}/provider/frame",
                                json=event,
                                headers=next_headers,
                            )
                            assert wrote.status_code == 200
                            if wrote.json()["data"]["state"] == "accepted":
                                break
                            await asyncio.sleep(0.005)
                frames = await control.get(f"{next_uri}/stdout/0", headers=next_headers)
                assert json.loads(frames.json()["data"]["line"]) == {
                    "native_frame_count": 2
                }
                assert (
                    await control.get(
                        f"{next_uri}/provider/status", headers=next_headers
                    )
                ).json()["data"] == {"state": "finished"}

                assert (
                    await control.post(f"{next_uri}/cancel", headers=next_headers)
                ).status_code == 200

                # Abrupt loss of the App authority while the native lane is
                # still waiting for its next frame must revoke without polling.
                interrupted = {
                    **scope,
                    "request_id": "disconnect-fixture",
                    "execution_round": 8,
                }
                assert (
                    await _command(
                        app,
                        action="issue",
                        request_id=interrupted["request_id"],
                        scope=interrupted,
                    )
                    == b"issued"
                )
                opened = await control.post(f"{_BASE}/registered", json=interrupted)
                assert opened.status_code == 201
                disconnected = opened.json()["data"]
                active_uri = f"{_BASE}/{disconnected['request_id']}"
                active_headers = {
                    "x-sakura-session-token": disconnected["session_token"]
                }
                active_request = await _ready(control, active_uri, active_headers)
                assert (
                    await control.post(
                        f"{active_uri}/provider/frame",
                        json={**frame, "call_id": active_request["call_id"]},
                        headers=active_headers,
                    )
                ).status_code == 200
                retired = root / "daemon" / "retired"
                last_retired = retired.read_text(encoding="ascii")
                app.kill()
                await app.wait()
                async with asyncio.timeout(4):
                    while retired.read_text(encoding="ascii") == last_retired:
                        await asyncio.sleep(0.01)
                assert (
                    await control.get(
                        f"{active_uri}/provider/status", headers=active_headers
                    )
                ).status_code in {403, 409}
                assert (
                    await control.post(f"{active_uri}/cancel", headers=active_headers)
                ).status_code == 200
        finally:
            for child in (daemon, app):
                if child is not None and child.returncode is None:
                    child.terminate()
                    try:
                        await asyncio.wait_for(child.wait(), 5)
                    except TimeoutError:
                        child.kill()
                        await child.wait()


if __name__ == "__main__":
    mode, path = sys.argv[1:]
    asyncio.run(
        {"authority": _authority_process, "daemon": _daemon_process}[mode](Path(path))
    )
