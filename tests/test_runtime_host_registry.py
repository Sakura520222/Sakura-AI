"""An App catalog uses fresh protected daemon proof without gaining a task factory."""

import stat
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from backend.services import runtime_catalog
from backend.services import runtime_host_registry as host
from sandboxer.src.sakura_ai_sandboxer.codex_approvals import CodexApprovalMode

_LOCAL_ID = "sha256:" + "a" * 64
_OCI = "sha256:" + "b" * 64
_BACKEND = "opencode"


@pytest.fixture
def artifacts(tmp_path, monkeypatch):
    root = tmp_path
    path = root / "sandboxd.sock"
    directory = SimpleNamespace(
        st_dev=4, st_ino=5, st_uid=0, st_gid=9473, st_mode=stat.S_IFDIR | 0o750
    )
    socket = SimpleNamespace(
        st_dev=4, st_ino=12, st_uid=0, st_gid=9473, st_mode=stat.S_IFSOCK | 0o660
    )
    policy = SimpleNamespace(
        root=root,
        image_digest=_LOCAL_ID,
        app_uid=1000,
        app_gid=1001,
        daemon_uid=0,
        socket_group=9473,
        identity=(4, 5, 4, 6),
        content_digest=b"x" * 32,
        current=lambda: True,
    )
    monkeypatch.setattr(host, "load_opencode_enrollment", lambda _root: policy)
    registry = host.SandboxRuntimeHostRegistry(path.as_posix(), codex_enrollment=None)
    # Once the constructor has canonicalized the (nonexistent) fixture UDS,
    # emulate Linux identities without a fake local provider or Docker host.
    monkeypatch.setattr(host.os, "geteuid", lambda: 1000, raising=False)
    monkeypatch.setattr(host.os, "getegid", lambda: 1001, raising=False)
    original = Path.lstat

    def fake_lstat(selected, *args, **kwargs):
        if selected == path:
            return socket
        if selected == root:
            return directory
        return original(selected, *args, **kwargs)

    monkeypatch.setattr(Path, "lstat", fake_lstat)
    proof = {
        "backend": _BACKEND,
        "version": "1.19.6",
        "protocol": "acp-v1",
        "manifest_digest": None,
        "local_config_digest": _LOCAL_ID,
        "enrollment_digest": policy.content_digest.hex(),
    }
    request = AsyncMock(return_value={"data": {"artifact": proof}})
    monkeypatch.setattr(host, "sandbox_request", request)
    return SimpleNamespace(
        registry=registry,
        policy=policy,
        proof=proof,
        request=request,
        directory=directory,
        socket=socket,
        path=path,
    )


@pytest.mark.asyncio
async def test_missing_manifest_never_asks_daemon(artifacts, tmp_path, monkeypatch):
    monkeypatch.setattr(host, "load_opencode_enrollment", lambda _root: None)
    registry = host.SandboxRuntimeHostRegistry(
        (tmp_path / "another.sock").as_posix(), codex_enrollment=None
    )
    assert not await registry.list_candidates(_BACKEND)
    assert not await registry.diagnostics("codex_app_server")
    assert not await registry.diagnostics("claude_code")
    artifacts.request.assert_not_awaited()


@pytest.mark.asyncio
async def test_registry_uses_exact_manifest_digest_and_never_routes_probe_only_artifact(
    artifacts,
):
    registry = artifacts.registry
    (local,) = await registry.diagnostics(_BACKEND)
    assert local.local_config_digest == _LOCAL_ID
    assert local.manifest_digest is None and local.protocol_verified is False
    assert "enrollment_digest" not in local.model_dump()
    assert await registry.list_candidates(_BACKEND) == ()
    artifacts.policy.image_digest = "example.test/opencode@" + _OCI
    artifacts.proof["manifest_digest"] = _OCI
    (candidate,) = await registry.list_candidates(_BACKEND)
    assert candidate.digest == _OCI
    assert await registry.verify(candidate) == runtime_catalog.VerifiedArtifact(
        candidate, "sandboxd"
    )
    assert (
        await registry.verify(candidate.model_copy(update={"digest": _LOCAL_ID}))
        is None
    )
    assert await registry.can_route(candidate) is False
    assert await runtime_catalog.can_select(registry, candidate) is False


@pytest.mark.asyncio
async def test_opencode_chat_requires_an_enrolled_factory_and_exact_manifest(artifacts):
    path = artifacts.path.as_posix()
    policy = artifacts.policy
    policy.image_digest = "example.test/opencode@" + _OCI
    policy.model_id = "fixture-model"
    policy.admits = lambda **_: policy.current()
    artifacts.proof["manifest_digest"] = _OCI
    enrollment = SimpleNamespace(policy=policy, socket_path=path)
    registry = host.SandboxRuntimeHostRegistry(
        path, codex_enrollment=None, opencode_enrollment=enrollment
    )
    (candidate,) = await registry.list_candidates(_BACKEND)
    assert await runtime_catalog.can_select(registry, candidate)
    assert not await runtime_catalog.can_select(
        registry, candidate.model_copy(update={"digest": _LOCAL_ID})
    )
    policy.current = lambda: False
    assert not await runtime_catalog.can_select(registry, candidate)


@pytest.mark.asyncio
async def test_codex_inventory_uses_the_apps_enrollment_for_this_socket(artifacts):
    path = artifacts.path.as_posix()
    unrelated = SimpleNamespace(
        policy=artifacts.policy, socket_path="/other/sandboxd.sock"
    )
    registry = host.SandboxRuntimeHostRegistry(path, codex_enrollment=unrelated)
    assert await registry.diagnostics("codex_app_server") == ()
    artifacts.request.assert_not_awaited()
    enrolled = SimpleNamespace(policy=artifacts.policy, socket_path=path)
    registry = host.SandboxRuntimeHostRegistry(path, codex_enrollment=enrolled)
    artifacts.proof.update(
        backend="codex_app_server", version=host.PINNED_RELEASE, protocol="jsonl"
    )
    (codex,) = await registry.diagnostics("codex_app_server")
    assert codex.protocol == "jsonl" and codex.local_config_digest == _LOCAL_ID
    assert not codex.protocol_verified
    artifacts.policy.image_digest = "example.test/codex@" + _OCI
    artifacts.policy.workspace_modes = frozenset()
    artifacts.proof["manifest_digest"] = _OCI
    (candidate,) = await registry.list_candidates("codex_app_server")
    assert not await runtime_catalog.can_select(registry, candidate)
    artifacts.policy.workspace_modes = frozenset({CodexApprovalMode.ASK})
    assert await runtime_catalog.can_select(registry, candidate)
    artifacts.policy.workspace_modes = frozenset({CodexApprovalMode.BYPASS})
    assert await runtime_catalog.can_select(registry, candidate)
    assert not await runtime_catalog.can_select(
        registry, candidate.model_copy(update={"digest": _LOCAL_ID})
    )
    artifacts.policy.current = lambda: False
    assert not await runtime_catalog.can_select(registry, candidate)


@pytest.mark.asyncio
async def test_claude_inventory_and_explicit_probe_keep_task_selection_disabled(
    artifacts, monkeypatch
):
    artifacts.registry._claude = artifacts.policy
    artifacts.policy.image_digest = "example.test/claude@" + _OCI
    artifacts.proof.update(
        backend="claude_code",
        version=host.CLAUDE_SDK_VERSION,
        protocol="claude-agent-sdk",
        manifest_digest=_OCI,
    )
    (artifact,) = await artifacts.registry.diagnostics("claude_code")
    assert not artifact.protocol_verified and artifact.local_config_digest == _LOCAL_ID
    (candidate,) = await artifacts.registry.list_candidates("claude_code")
    assert candidate.digest == _OCI and not await artifacts.registry.can_route(
        candidate
    )

    probe = AsyncMock()
    monkeypatch.setattr(host, "probe_claude_code", probe)
    runner = SimpleNamespace(
        config=SimpleNamespace(socket_path=artifacts.path.as_posix())
    )
    initialized = await artifacts.registry.probe_claude_protocol(
        runner,
        isolation_id=uuid4(),
        read_idle_seconds=1,
    )
    assert initialized and initialized.protocol_verified
    assert not (await artifacts.registry.diagnostics("claude_code"))[
        0
    ].protocol_verified
    probe.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "drift",
    [
        "directory",
        "directory_mode",
        "owner",
        "mode",
        "process",
        "manifest",
        "manifest_hash",
        "image",
        "protocol",
        "peer_replaced",
    ],
)
async def test_registry_rejects_drift(artifacts, drift, monkeypatch):
    match drift:
        case "directory":
            artifacts.directory.st_ino += 1
        case "directory_mode":
            artifacts.directory.st_mode |= 0o020
        case "owner":
            artifacts.socket.st_uid = 1000
        case "mode":
            artifacts.socket.st_mode |= 0o007
        case "process":
            monkeypatch.setattr(host.os, "geteuid", lambda: 9000)
        case "manifest":
            artifacts.policy.current = lambda: False
        case "manifest_hash":
            artifacts.proof["enrollment_digest"] = "d" * 64
        case "image":
            artifacts.proof["local_config_digest"] = _OCI
        case "protocol":
            artifacts.proof["protocol"] = "jsonl"
        case "peer_replaced":

            async def replace_socket(*_args):
                artifacts.socket.st_ino += 1
                return {"data": {"artifact": artifacts.proof}}

            artifacts.request.side_effect = replace_socket
    assert await artifacts.registry.diagnostics(_BACKEND) == ()


@pytest.mark.asyncio
async def test_explicit_opencode_probe_requires_same_daemon_and_rechecks_artifact(
    artifacts, monkeypatch
):
    registry = artifacts.registry
    handshake = AsyncMock()
    monkeypatch.setattr(host, "probe_opencode", handshake)
    runner = SimpleNamespace(
        config=SimpleNamespace(socket_path="/unconfirmed/other.sock")
    )
    scope = uuid4()
    assert (
        await registry.probe_opencode_protocol(
            runner, isolation_id=scope, read_idle_seconds=1
        )
        is None
    )
    handshake.assert_not_awaited()
    runner.config.socket_path = artifacts.path.as_posix()
    proved = await registry.probe_opencode_protocol(
        runner, isolation_id=scope, read_idle_seconds=1
    )
    assert (
        proved and proved.protocol_verified and proved.local_config_digest == _LOCAL_ID
    )
    handshake.assert_awaited_once()
    assert not (await registry.diagnostics(_BACKEND))[0].protocol_verified

    async def drift(*_args, **_kwargs):
        artifacts.policy.current = lambda: False

    handshake.side_effect = drift
    assert (
        await registry.probe_opencode_protocol(
            runner, isolation_id=scope, read_idle_seconds=1
        )
        is None
    )
