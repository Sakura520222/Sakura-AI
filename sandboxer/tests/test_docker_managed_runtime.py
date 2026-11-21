from __future__ import annotations

import asyncio
import json
from dataclasses import replace

import pytest
from sakura_ai_sandboxer.claude_enrollment import CLAUDE_BACKEND, CLAUDE_SDK_VERSION
from sakura_ai_sandboxer.codex_enrollment import (
    ENROLLMENT_SCHEMA,
    PINNED_RELEASE,
    RELEASE_LABEL,
    SCHEMA_LABEL,
    CodexEnrollment,
)
from sakura_ai_sandboxer.docker_runtime import (
    DOCKER_CLI_ENV,
    DockerRuntimeAdapter,
    _CommandResult,
)
from sakura_ai_sandboxer.errors import (
    CleanupFailedError,
    ImageUnavailableError,
    InvalidRequestError,
    RuntimeUnavailableError,
)
from sakura_ai_sandboxer.managed_protocol import (
    BACKEND_ARGV,
    CLAUDE_BACKEND_ARGV,
    MAX_LINE_BYTES,
    OPENCODE_BACKEND_ARGV,
)
from sakura_ai_sandboxer.managed_sessions import ManagedBackendLaunch
from test_docker_runtime import IMAGE, _config, _request, _workspace

_LOCAL_ID = "sha256:" + "b" * 64
_CODEX_DEPLOYMENT_IMAGE = "sha256:" + "a" * 64
_RUNTIME_ID = "managed-" + "c" * 32
_CONTAINER_ID = "managed-container"


def _deadline():
    return asyncio.get_running_loop().time() + 2


class _Input:
    def __init__(self):
        self.lines = []
        self.closed = False

    def write(self, line):
        self.lines.append(line)

    async def drain(self):
        return None

    def close(self):
        self.closed = True


class _FixtureProcess:
    def __init__(self):
        self.stdin = _Input()
        self.stdout = asyncio.StreamReader()
        self.returncode = None
        self.reaped = False

    def kill(self):
        self.stdout.feed_eof()
        self.returncode = -9

    async def wait(self):
        self.reaped = True
        return self.returncode


class _Docker:
    def __init__(self, root, key, monkeypatch):
        self.key = key
        self.calls = []
        self.spawn_calls = []
        self.process = None
        self.image_metadata = [_LOCAL_ID, [IMAGE], "linux", {"Env": ["PATH=/ignored"]}]
        self.on_create = None
        self.on_spawn = None
        self.remove_fails = False
        self.adapter = DockerRuntimeAdapter(
            _config(root, egress_network="bridge"),
            command_runner=self.run,
            enable_managed_backend=True,
        )
        monkeypatch.setattr(asyncio, "create_subprocess_exec", self.spawn)
        self.launch = ManagedBackendLaunch(
            _RUNTIME_ID, self.adapter.workspace_resolver.resolve_snapshot(key), IMAGE
        )

    async def run(self, argv, deadline):
        self.calls.append(argv)
        if argv[1:3] == ("image", "inspect"):
            return _CommandResult(0, json.dumps(self.image_metadata).encode())
        if argv[1] == "create":
            if self.on_create:
                await self.on_create()
            return _CommandResult(0, _CONTAINER_ID.encode())
        if argv[1] == "inspect":
            return _CommandResult(0, b"true\n")
        if argv[1] == "rm" and self.remove_fails:
            return _CommandResult(1, stderr=b"is not running")
        return _CommandResult(0)

    async def spawn(self, *argv, **kwargs):
        self.spawn_calls.append((argv, kwargs))
        if self.on_spawn:
            await self.on_spawn()
        self.process = _FixtureProcess()
        return self.process

    async def open(self):
        return await self.adapter.open_backend(
            self.launch, cancel_event=asyncio.Event(), deadline=_deadline()
        )

    async def cancel(self):
        await self.adapter.cancel(_RUNTIME_ID, deadline=_deadline())


@pytest.fixture
def docker(tmp_path, monkeypatch):
    return _Docker(*_workspace(tmp_path), monkeypatch)


def _deployment_enrollment(root):
    return CodexEnrollment(
        root,
        _CODEX_DEPLOYMENT_IMAGE,
        "fixture",
        0,
        0,
        0,
        0,
        9473,
        (0, 0, 0, 0),
        b"synthetic identity",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("codex_enrolled", [False, True])
async def test_opencode_runtime_uses_separate_image_fixed_entrypoint_and_deny_all_environment(
    docker,
    codex_enrolled,
):
    opencode_image = "sha256:" + "e" * 64
    docker.adapter = DockerRuntimeAdapter(
        docker.adapter.config,
        command_runner=docker.run,
        opencode_image_reference=opencode_image,
        managed_enrollment=_deployment_enrollment(docker.launch.workspace.path)
        if codex_enrolled
        else None,
    )
    docker.image_metadata = [
        opencode_image,
        [],
        "linux",
        {
            "Env": [
                "PATH=/untrusted",
                "XDG_CONFIG_HOME=/untrusted",
                "NODE_VERSION=fixture",
                "OPENCODE_DISABLE_LSP_DOWNLOAD=0",
            ]
        },
    ]
    docker.launch = replace(
        docker.launch, backend="opencode_acp", image_digest=opencode_image
    )

    with pytest.raises(RuntimeUnavailableError, match="not admitted"):
        await docker.adapter.open_backend(
            replace(docker.launch, image_digest=IMAGE),
            cancel_event=asyncio.Event(),
            deadline=_deadline(),
        )
    await docker.open()
    image_inspect, create, _running = docker.calls
    assert image_inspect[-1] == opencode_image
    assert create[create.index("--entrypoint") + 1] == OPENCODE_BACKEND_ARGV[0]
    assert create[-len(OPENCODE_BACKEND_ARGV) :] == (
        opencode_image,
        *OPENCODE_BACKEND_ARGV[1:],
    )
    assert create[create.index("--network") + 1] == "none"
    assert create[create.index("--user") + 1] == "65532:65532"
    assert "--read-only" in create and create.count("--mount") == 1
    assert 'OPENCODE_PERMISSION={"*":"deny"}' in create
    assert "OPENCODE_DISABLE_PROJECT_CONFIG=1" in create
    assert {
        "XDG_CONFIG_HOME=/home/agent/.config",
        "NODE_VERSION=",
        "OPENCODE_DISABLE_LSP_DOWNLOAD=1",
    } <= set(create)
    assert not any("/untrusted" in argument for argument in create)
    assert not any(
        "PROVIDER" in argument or "CODEX_HOME" in argument for argument in create
    )
    await docker.cancel()


@pytest.mark.asyncio
async def test_claude_initialization_uses_pinned_sdk_image_without_host_mounts(docker):
    image = "sha256:" + "f" * 64
    docker.adapter._claude_image_reference = image
    labels = {
        "org.sakura-ai.claude.sdk.version": CLAUDE_SDK_VERSION,
        "org.opencontainers.image.source": "https://github.com/anthropics/claude-agent-sdk-python",
    }
    metadata = {"Env": ["ANTHROPIC_API_KEY=fixture"], "Labels": labels}
    docker.image_metadata = [image, [], "linux", metadata]
    docker.launch = replace(docker.launch, backend=CLAUDE_BACKEND, image_digest=image)

    with pytest.raises(ImageUnavailableError):
        await docker.open()
    assert len(docker.calls) == 1
    metadata["Env"] = ["NODE_VERSION=fixture", "XDG_CONFIG_HOME=/untrusted"]
    labels["org.sakura-ai.claude.sdk.version"] = "0.0.0"
    with pytest.raises(ImageUnavailableError):
        await docker.open()
    labels["org.sakura-ai.claude.sdk.version"] = CLAUDE_SDK_VERSION
    await docker.open()
    create = next(command for command in docker.calls if command[1] == "create")
    assert create[create.index("--entrypoint") + 1] == CLAUDE_BACKEND_ARGV[0]
    assert create[-len(CLAUDE_BACKEND_ARGV):] == (image, *CLAUDE_BACKEND_ARGV[1:])
    assert create[create.index("--network") + 1] == "none"
    assert create[create.index("--user") + 1] == "65532:65532"
    assert "--read-only" in create and "--mount" not in create
    assert "CLAUDE_CONFIG_DIR=/home/agent/.claude" in create
    assert "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1" in create
    assert not any("/untrusted" in argument or "PROVIDER" in argument or "API_KEY" in argument for argument in create)
    await docker.cancel()
    assert not docker.adapter._workspace_leases


@pytest.mark.asyncio
async def test_managed_start_uses_verified_image_fixed_offline_argv_and_bounded_duplex(
    docker,
):
    channel = await docker.open()
    image_inspect, create, running = docker.calls
    assert image_inspect[-1] == IMAGE
    assert create[-len(BACKEND_ARGV) - 1 :] == (_LOCAL_ID, *BACKEND_ARGV)
    assert running[1:] == ("inspect", "--format={{json .State.Running}}", _CONTAINER_ID)
    assert {
        "--interactive",
        "--read-only",
        "--no-healthcheck",
        "--pids-limit",
        "--memory",
        "--cpus",
        "--memory-swap",
        "--ulimit",
        "--tmpfs",
        "no-new-privileges:true",
        "CODEX_HOME=/home/agent",
    } <= set(create)
    assert "--tty" not in create and "--privileged" not in create
    for flag, value in (
        ("--pull", "never"),
        ("--network", "none"),
        ("--log-driver", "none"),
        ("--user", "65532:65532"),
        ("--cap-drop", "ALL"),
        ("--ipc", "private"),
        ("--cgroupns", "private"),
    ):
        assert create[create.index(flag) + 1] == value
    tmpfs = [create[i + 1] for i, item in enumerate(create) if item == "--tmpfs"]
    assert len(tmpfs) == 2
    assert all(
        ":rw,noexec,nosuid,nodev,uid=65532,gid=65532,mode=0700,size=" in mount
        for mount in tmpfs
    )
    assert create.count("--mount") == 1
    assert not any("docker.sock" in item or "VIRTUAL_ENV" in item for item in create)
    assert create[create.index("--mount") + 1] == (
        f"type=bind,src={docker.launch.workspace.path},dst=/workspace,"
        "readonly,bind-recursive=disabled,bind-propagation=rprivate"
    )
    assert docker.spawn_calls == [
        (
            ("docker", "start", "--attach", "--interactive", _CONTAINER_ID),
            {
                "stdin": asyncio.subprocess.PIPE,
                "stdout": asyncio.subprocess.PIPE,
                "stderr": asyncio.subprocess.DEVNULL,
                "env": DOCKER_CLI_ENV,
                "limit": MAX_LINE_BYTES,
            },
        )
    ]
    await channel.send_line(b'{"id":1}\n')
    assert docker.process.stdin.lines == [b'{"id":1}\n']
    with pytest.raises(RuntimeUnavailableError):
        await channel.send_line(b"x" * (MAX_LINE_BYTES + 1))
    progress = []
    reader = asyncio.create_task(
        channel.receive_line(20, on_progress=lambda: progress.append(True))
    )
    docker.process.stdout.feed_data(b'{"ok"')
    await asyncio.sleep(0)
    assert progress == [True] and not reader.done()
    docker.process.stdout.feed_data(b":1}\n{}\n")
    assert await reader == b'{"ok":1}\n'
    assert (
        await channel.receive_line(20, on_progress=lambda: progress.append(True))
        == b"{}\n"
    )
    assert progress == [True, True]
    await docker.cancel()
    assert docker.process.stdin.closed and docker.process.reaped
    assert [call[1] for call in docker.calls][-2:] == ["kill", "rm"]
    assert not docker.adapter._workspace_leases


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("index", "value"),
    [
        (0, "latest"),
        (1, []),
        (2, "windows"),
        (3, {"Volumes": {"/workspace": {}}}),
        (3, {"Env": ["OPENAI_API_KEY=synthetic"]}),
        (3, None),
    ],
)
async def test_managed_disallows_unverified_image_metadata(docker, index, value):
    docker.image_metadata[index] = value
    with pytest.raises(ImageUnavailableError):
        await docker.open()
    assert len(docker.calls) == 1
    assert not docker.spawn_calls
    assert not docker.adapter._workspace_leases


@pytest.mark.asyncio
async def test_managed_launch_is_disabled_without_explicit_internal_admission(docker):
    adapter = DockerRuntimeAdapter(
        _config(docker.adapter.workspace_resolver.root), command_runner=docker.run
    )
    with pytest.raises(RuntimeUnavailableError):
        await adapter.open_backend(
            docker.launch, cancel_event=asyncio.Event(), deadline=_deadline()
        )
    assert not docker.calls and not docker.spawn_calls


@pytest.mark.asyncio
async def test_docker_exec_and_duplex_use_same_exclusive_workspace_lease(docker):
    await docker.adapter._acquire_workspace_lease(
        "ordinary-exec", docker.launch.workspace
    )
    with pytest.raises(InvalidRequestError, match="active execution"):
        await docker.open()
    assert not docker.calls
    await docker.adapter._release_workspace_lease(
        "ordinary-exec", docker.launch.workspace
    )
    await docker.open()
    with pytest.raises(InvalidRequestError, match="active execution"):
        await docker.adapter.execute(
            _request(docker.key),
            cancel_event=asyncio.Event(),
            deadline=_deadline(),
            max_output_bytes=100,
        )
    with pytest.raises(InvalidRequestError, match="active execution"):
        await docker.adapter.open_backend(
            replace(docker.launch, request_id="managed-" + "d" * 32),
            cancel_event=asyncio.Event(),
            deadline=_deadline(),
        )
    await docker.cancel()
    assert not docker.adapter._workspace_leases


@pytest.mark.asyncio
@pytest.mark.parametrize("during_attach", [False, True])
async def test_replaced_workspace_revokes_managed_channel_before_return(
    docker, during_attach
):
    async def replace_workspace():
        workspace = docker.launch.workspace.path
        workspace.rename(workspace.with_name("replaced"))
        workspace.mkdir()

    if during_attach:
        docker.on_spawn = replace_workspace
    else:
        docker.on_create = replace_workspace
    with pytest.raises(InvalidRequestError, match="identity changed"):
        await docker.open()
    assert bool(docker.spawn_calls) is during_attach
    assert [call[1] for call in docker.calls][-2:] == ["kill", "rm"]
    assert not docker.adapter._workspace_leases


@pytest.mark.asyncio
async def test_managed_start_cancellation_reaps_late_cli_before_releasing_lease(docker):
    attaching = asyncio.Event()
    finish = asyncio.Event()

    async def blocked_attach():
        attaching.set()
        await finish.wait()

    docker.on_spawn = blocked_attach
    opening = asyncio.create_task(docker.open())
    await attaching.wait()
    opening.cancel()
    cancel = asyncio.create_task(docker.cancel())
    await asyncio.sleep(0)
    assert docker.adapter._workspace_leases
    finish.set()
    with pytest.raises(asyncio.CancelledError):
        await opening
    await cancel
    assert docker.process.reaped
    assert [call[1] for call in docker.calls][-2:] == ["kill", "rm"]
    assert not docker.adapter._workspace_leases


@pytest.mark.asyncio
async def test_managed_rm_failure_fences_workspace_until_confirmed_removal(docker):
    await docker.open()
    docker.remove_fails = True
    with pytest.raises(CleanupFailedError):
        await docker.cancel()
    assert docker.process.reaped
    assert [
        lease.cleanup_pending for lease in docker.adapter._workspace_leases.values()
    ] == [True]
    with pytest.raises(InvalidRequestError, match="cleanup"):
        await docker.adapter.execute(
            _request(docker.key),
            cancel_event=asyncio.Event(),
            deadline=_deadline(),
            max_output_bytes=100,
        )
    docker.remove_fails = False
    await docker.cancel()
    assert not docker.adapter._workspace_leases


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("data", "message"), [(b"123456789\n", "frame bound"), (b"abc", "mid-frame")]
)
async def test_managed_attachment_rejects_oversized_and_incomplete_stdio(
    docker, data, message
):
    channel = await docker.open()
    docker.process.stdout.feed_data(data)
    docker.process.stdout.feed_eof()
    with pytest.raises(RuntimeUnavailableError, match=message):
        await channel.receive_line(8, on_progress=lambda: None)
    await docker.cancel()


@pytest.mark.asyncio
@pytest.mark.parametrize("enrolled", [False, True])
async def test_provider_socket_is_opt_in_mounted_readonly_and_revoked_by_docker(
    docker,
    monkeypatch,
    enrolled,
):
    from sakura_ai_sandboxer.provider_socket import (
        ProviderSocket,
        ProviderSocketBinding,
    )

    order = []
    owner_checks = []
    directory = docker.launch.workspace.path.with_name("provider-fixture")

    class FixtureSocket:
        codex_startup_config = None

        def __init__(self):
            self.directory = directory
            self.read_idle_ms = 12_000

        def verify(self):
            order.append("verify")

        def revoke(self):
            order.append("revoke")

        async def close(self, deadline):
            assert deadline > asyncio.get_running_loop().time()
            order.append("close")

    async def provider(body):
        pytest.fail("The mock Docker invocation must not open a provider stream")
        yield b""

    attachment = FixtureSocket()

    async def open_socket(
        root, binding, *, uid, gid, read_idle, max_response_bytes, verify_owner
    ):
        assert binding.runtime_id == _RUNTIME_ID and binding.model_id == "fixture"
        assert (
            uid == 65532 and gid == 65532 and read_idle == 12 and max_response_bytes > 0
        )
        owner_checks.append(verify_owner)
        verify_owner()
        order.append("open")
        return attachment

    monkeypatch.setattr(ProviderSocket, "open", open_socket)
    if enrolled:
        monkeypatch.setattr(CodexEnrollment, "current", lambda self: True)
        docker.adapter = DockerRuntimeAdapter(
            docker.adapter.config,
            command_runner=docker.run,
            opencode_image_reference="sha256:" + "e" * 64,
            managed_enrollment=_deployment_enrollment(docker.launch.workspace.path),
        )
        docker.image_metadata = [
            _CODEX_DEPLOYMENT_IMAGE,
            [],
            "linux",
            {
                "Labels": {
                    RELEASE_LABEL: PINNED_RELEASE,
                    SCHEMA_LABEL: ENROLLMENT_SCHEMA,
                }
            },
        ]
        docker.launch = replace(docker.launch, image_digest=_CODEX_DEPLOYMENT_IMAGE)
    docker.launch = replace(
        docker.launch,
        provider_binding=ProviderSocketBinding(_RUNTIME_ID, "fixture", provider, 12),
    )
    await docker.open()
    create = next(call for call in docker.calls if call[1] == "create")
    assert create[create.index("--network") + 1] == "none"
    assert create.count("--mount") == (1 if enrolled else 2)
    if enrolled:
        assert not any("dst=/workspace" in flag for flag in create)
        assert _CODEX_DEPLOYMENT_IMAGE in create
    assert create[-1] == "/usr/local/bin/sakura-provider-launcher"
    assert "SAKURA_PROVIDER_READ_IDLE_MS=12000" in create
    assert BACKEND_ARGV[0] not in create
    assert (
        f"type=bind,src={directory},dst=/run/sakura-provider,"
        "readonly,bind-recursive=disabled,bind-propagation=rprivate"
    ) in create
    workspace = docker.launch.workspace.path
    workspace.rename(workspace.with_name("replaced"))
    workspace.mkdir()
    with pytest.raises(RuntimeUnavailableError, match="no longer authorized"):
        owner_checks[0]()
    await docker.cancel()
    assert order[0] == "open" and order.count("verify") >= 3
    assert order[-2:] == ["revoke", "close"] and not docker.adapter._workspace_leases


@pytest.mark.asyncio
async def test_provider_binding_cannot_move_to_another_managed_runtime(docker):
    from sakura_ai_sandboxer.provider_socket import ProviderSocketBinding

    async def provider(body):
        yield b""

    docker.launch = replace(
        docker.launch,
        provider_binding=ProviderSocketBinding(
            "managed-" + "d" * 32, "fixture", provider, 12
        ),
    )
    with pytest.raises(InvalidRequestError, match="binding does not match"):
        await docker.open()
    assert not docker.calls and not docker.spawn_calls
