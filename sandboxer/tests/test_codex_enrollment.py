"""Regression coverage for the deployment-owned, registered-only Codex lane."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

import pytest
from sakura_ai_sandboxer.codex_enrollment import (
    AUTHORITY_DIRECTORY,
    ENROLLMENT_SCHEMA,
    MANIFEST_NAME,
    PINNED_RELEASE,
    RELEASE_LABEL,
    SCHEMA_LABEL,
    EnrollmentUnavailable,
    _enrollment_fields,
    load_codex_enrollment,
)
from sakura_ai_sandboxer.config import SandboxdConfig
from sakura_ai_sandboxer.docker_runtime import DockerRuntimeAdapter, _CommandResult
from sakura_ai_sandboxer.errors import ImageUnavailableError
from sakura_ai_sandboxer.server import create_deployment_app

from backend.services.codex_deployment import app_codex_enrollment

_CODEX = "sha256:" + "a" * 64
_AGENT = "sha256:" + "b" * 64
_MODEL = "fixture-text-model"
_GROUP = 9473
_LINUX_ROOT = sys.platform == "linux" and getattr(os, "geteuid", lambda: -1)() == 0


def _fields(**overrides):
    return {
        "schema": ENROLLMENT_SCHEMA,
        "release": PINNED_RELEASE,
        "image_digest": _CODEX,
        "model_id": _MODEL,
        "app_uid": 0,
        "app_gid": 0,
        "daemon_uid": 0,
        "daemon_gid": 0,
        "socket_group": _GROUP,
        **overrides,
    }


@pytest.mark.parametrize(
    "overrides",
    [
        {"schema": "previous"},
        {"release": "0.0.0"},
        {"image_digest": "mutable:latest"},
        {"model_id": "other/route"},
        {"app_uid": 65532},
        {"daemon_uid": 65532},
        {"socket_group": 9472},
        {"app_gid": True},
        {"path": "/tmp/untrusted"},
    ],
)
def test_manifest_schema_rejects_unapproved_identity_fields(overrides):
    with pytest.raises(ValueError):
        _enrollment_fields(json.dumps(_fields(**overrides)).encode())


def test_duplicate_manifest_fields_are_invalid():
    body = json.dumps(_fields()).removesuffix("}") + ', "app_uid": 0}'
    with pytest.raises(ValueError, match="Duplicate"):
        _enrollment_fields(body.encode())


def _config(root, workspace, **overrides):
    return SandboxdConfig(
        **{
            "socket_path": str(root / "sandboxd.sock"),
            "workspace_root": str(workspace),
            "runtime_name": "docker",
            "instance_id": "fixture-codex-deploy",
            "runner_image_digest": _AGENT,
            **overrides,
        }
    )


def _routes(app):
    return {route.path for route in app.routes}


@pytest.mark.asyncio
async def test_factory_without_manifest_has_no_registration_routes(tmp_path):
    root = tmp_path / "control"
    workspaces = tmp_path / "workspace"
    root.mkdir()
    workspaces.mkdir()
    config = _config(root, workspaces)
    assert "/v1/runtime-sessions/registered" not in _routes(
        create_deployment_app(config)
    )
    async with app_codex_enrollment(config.socket_path) as enrollment:
        assert enrollment is None


@pytest.fixture
def installed():
    if not _LINUX_ROOT:
        pytest.skip("Linux root is required to provision protected fixture identities")
    # A pytest basetemp can exceed Linux AF_UNIX pathname length.
    with tempfile.TemporaryDirectory(prefix="s745-ce-", dir="/tmp") as temporary:
        fixture_root = Path(temporary)
        root = fixture_root / "control"
        workspace = fixture_root / "workspace"
        root.mkdir()
        workspace.mkdir()
        os.chown(root, 0, _GROUP)
        root.chmod(0o750)
        authority = root / AUTHORITY_DIRECTORY
        authority.mkdir()
        os.chown(authority, 0, _GROUP)
        authority.chmod(0o750)
        manifest = root / MANIFEST_NAME
        manifest.write_text(
            json.dumps(_fields(app_gid=os.getegid(), daemon_gid=os.getegid()))
        )
        os.chown(manifest, 0, _GROUP)
        manifest.chmod(0o640)
        yield root, workspace, manifest


@pytest.mark.asyncio
async def test_invalid_manifest_disables_both_factories(installed):
    root, workspace, manifest = installed
    manifest.chmod(0o664)
    config = _config(root, workspace)
    with pytest.raises(EnrollmentUnavailable):
        load_codex_enrollment(root)
    assert "/v1/runtime-sessions/registered" not in _routes(
        create_deployment_app(config)
    )
    async with app_codex_enrollment(config.socket_path) as enrollment:
        assert enrollment is None


@pytest.mark.asyncio
async def test_manifest_drift_revokes_app_scope_and_authority_is_removed(installed):
    root, workspace, manifest = installed
    config = _config(root, workspace)
    async with app_codex_enrollment(config.socket_path) as enrollment:
        assert enrollment is not None
        scope = {"request_id": "scope", "image_digest": _CODEX, "model_id": _MODEL}

        async def live():
            return True

        enrollment.authority.issue(scope, live)
        assert await enrollment.authority.authorize(scope)
        assert "/v1/runtime-sessions/registered" in _routes(
            create_deployment_app(config)
        )
        assert "/v1/runtime-sessions/registered" not in _routes(
            create_deployment_app(_config(root, workspace, socket_group=_GROUP + 1))
        )
        assert "/v1/runtime-sessions/registered" not in _routes(
            create_deployment_app(_config(root, workspace, runner_image_digest=_CODEX))
        )
        manifest.write_text(manifest.read_text() + "\n")
        assert not await enrollment.authority.authorize(scope)
    assert not list((root / AUTHORITY_DIRECTORY).iterdir())


@pytest.mark.asyncio
async def test_dedicated_image_requires_matching_provenance_without_replacing_exec_image(
    installed,
):
    root, workspace, _ = installed
    enrollment = load_codex_enrollment(root)
    assert enrollment is not None
    calls = []
    config = {"Env": [], "Labels": {}}

    async def inspect(argv, _deadline):
        calls.append(argv)
        return _CommandResult(0, json.dumps([_CODEX, [], "linux", config]).encode())

    runtime = DockerRuntimeAdapter(
        _config(root, workspace),
        command_runner=inspect,
        managed_enrollment=enrollment,
    )
    assert runtime.image_reference == _AGENT
    deadline = asyncio.get_running_loop().time() + 2
    with pytest.raises(ImageUnavailableError):
        await runtime._inspect_managed_image(_CODEX, deadline)
    config["Labels"] = {RELEASE_LABEL: PINNED_RELEASE, SCHEMA_LABEL: ENROLLMENT_SCHEMA}
    assert await runtime._inspect_managed_image(_CODEX, deadline) == _CODEX
    assert all(call[-1] == _CODEX for call in calls)


@pytest.mark.asyncio
async def test_deployment_requires_registration_and_authority_before_start(installed):
    import httpx

    root, workspace, _ = installed
    app = create_deployment_app(_config(root, workspace))
    bare = {
        "backend": "codex_app_server",
        "request_id": "fixture",
        "workspace_key": "opaque",
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://fixture"
    ) as client:
        assert (await client.post("/v1/runtime-sessions", json=bare)).status_code == 403
        scope = {
            **bare,
            "task_id": 1,
            "execution_round": 1,
            "lease_fingerprint": "e" * 64,
            "image_digest": _CODEX,
            "model_id": _MODEL,
            "read_idle_seconds": 8.0,
        }
        assert (
            await client.post("/v1/runtime-sessions/registered", json=scope)
        ).status_code == 403
    assert not app.state.managed_backend_sessions._sessions
