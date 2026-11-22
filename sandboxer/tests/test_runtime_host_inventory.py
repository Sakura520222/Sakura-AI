"""Daemon inventory proofs are read-only and tied to protected host enrollment."""

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from sakura_ai_sandboxer.app import create_app
from sakura_ai_sandboxer.codex_approvals import CodexApprovalMode
from sakura_ai_sandboxer.codex_enrollment import (
    ENROLLMENT_SCHEMA,
    PINNED_RELEASE,
    RELEASE_LABEL,
    SCHEMA_LABEL,
    WORKSPACE_IMAGE_SCHEMA,
    EnrollmentUnavailable,
)
from sakura_ai_sandboxer.config import SandboxdConfig
from sakura_ai_sandboxer.docker_runtime import DockerRuntimeAdapter, _CommandResult
from sakura_ai_sandboxer.managed_protocol import OPENCODE_VERSION
from sakura_ai_sandboxer.opencode_enrollment import (
    OPENCODE_ENROLLMENT_SCHEMA,
    OPENCODE_MANIFEST_NAME,
    _opencode_fields,
    load_opencode_enrollment,
)

_EXEC = "sha256:" + "a" * 64
_LOCAL_ID = "sha256:" + "b" * 64
_MANIFEST = "sha256:" + "c" * 64
_QUALIFIED = "example.test/pinned-codex@" + _MANIFEST
_OPEN_LABELS = {
    "org.opencontainers.image.version": OPENCODE_VERSION,
    "org.opencontainers.image.source": "https://github.com/anomalyco/opencode",
}


def _fields(**changes):
    return {
        "schema": OPENCODE_ENROLLMENT_SCHEMA,
        "release": OPENCODE_VERSION,
        "image_digest": _LOCAL_ID,
        "app_uid": 1000,
        "app_gid": 1000,
        "daemon_uid": 0,
        "daemon_gid": 0,
        "socket_group": 9473,
        **changes,
    }


@pytest.mark.parametrize(
    "invalid",
    [
        {"model_id": " invalid-model"},
        {"image_digest": "untrusted:latest"},
        {"cwd": "/private"},
        {"daemon_uid": 1000},
        {"socket_group": 9472},
        {"app_uid": 65532},
        {"release": "1.2.3"},
    ],
)
def test_opencode_manifest_rejects_invalid_model_or_unprotected_identity(invalid):
    with pytest.raises(ValueError):
        _opencode_fields(json.dumps(_fields(**invalid)).encode())


def test_real_protected_manifest_is_pinned_and_revoked_on_mode_or_replacement():
    if sys.platform != "linux" or os.geteuid() != 0:
        pytest.skip("Linux root is required to provision protected fixture identities")
    with tempfile.TemporaryDirectory(
        prefix="sakura-opencode-proof-", dir="/tmp"
    ) as base:
        root = Path(base)
        os.chown(root, 0, 9473)
        root.chmod(0o750)
        file = root / OPENCODE_MANIFEST_NAME
        assert load_opencode_enrollment(root) is None
        file.write_text(json.dumps(_fields()))
        os.chown(file, 0, 9473)
        file.chmod(0o640)
        proof = load_opencode_enrollment(root)
        assert proof and proof.current()
        file.chmod(0o664)
        assert not proof.current()
        with pytest.raises(EnrollmentUnavailable):
            load_opencode_enrollment(root)
        file.chmod(0o640)
        old = file.with_name("previous.json")
        file.rename(old)
        file.symlink_to(old)
        assert not proof.current()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("workspace_modes", "schema"),
    [
        (frozenset(), ENROLLMENT_SCHEMA),
        (frozenset({CodexApprovalMode.BYPASS}), WORKSPACE_IMAGE_SCHEMA),
    ],
)
async def test_daemon_inspects_only_enrolled_images_and_separates_digest_types(
    tmp_path,
    workspace_modes,
    schema,
):
    calls = []
    codex_labels = {RELEASE_LABEL: PINNED_RELEASE, SCHEMA_LABEL: schema}
    codex_metadata = [_LOCAL_ID, [_QUALIFIED], "linux", {"Labels": codex_labels}]
    open_metadata = [_LOCAL_ID, [], "linux", {"Labels": _OPEN_LABELS}]
    codex_policy = SimpleNamespace(
        image_digest=_QUALIFIED,
        content_digest=b"x" * 32,
        current=lambda: True,
        workspace_modes=workspace_modes,
        executor_image_digest=None,
    )
    open_policy = SimpleNamespace(
        image_digest=_LOCAL_ID, content_digest=b"o" * 32, current=lambda: True
    )

    async def docker(argv, deadline):
        assert deadline > asyncio.get_running_loop().time()
        assert argv[:3] == ("docker", "image", "inspect")
        calls.append(argv[-1])
        return _CommandResult(
            0,
            json.dumps(
                codex_metadata if argv[-1] == _QUALIFIED else open_metadata
            ).encode(),
        )

    config = SandboxdConfig(
        workspace_root=str(tmp_path),
        runtime_name="docker",
        instance_id="runtime-proof-fixture",
        runner_image_digest=_EXEC,
    )
    plain = DockerRuntimeAdapter(
        config, command_runner=docker, opencode_image_reference=_LOCAL_ID
    )
    assert await plain.runtime_artifact_proof("opencode", deadline=0) is None
    assert calls == []

    runtime = DockerRuntimeAdapter(
        config,
        command_runner=docker,
        managed_enrollment=codex_policy,
        managed_opencode_enrollment=open_policy,
    )
    app = create_app(config, runtime=runtime)
    app.state.sandbox_service.mark_runtime_ready()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://fixture"
    ) as client:
        codex = (await client.get("/v1/runtime-artifacts/codex_app_server")).json()[
            "data"
        ]["artifact"]
        assert codex == {
            "backend": "codex_app_server",
            "version": PINNED_RELEASE,
            "protocol": "jsonl",
            "manifest_digest": _MANIFEST,
            "local_config_digest": _LOCAL_ID,
            "enrollment_digest": codex_policy.content_digest.hex(),
        }
        opencode = (await client.get("/v1/runtime-artifacts/opencode")).json()["data"][
            "artifact"
        ]
        assert (
            opencode["manifest_digest"] is None
            and opencode["local_config_digest"] == _LOCAL_ID
        )
        assert (await client.get("/v1/runtime-artifacts/claude_code")).json()[
            "data"
        ] == {"artifact": None}
        assert calls == [_QUALIFIED, _LOCAL_ID]

        codex_labels[SCHEMA_LABEL] = (
            ENROLLMENT_SCHEMA if workspace_modes else WORKSPACE_IMAGE_SCHEMA
        )
        assert (await client.get("/v1/runtime-artifacts/codex_app_server")).json()[
            "data"
        ] == {"artifact": None}
        codex_labels[SCHEMA_LABEL] = schema
        codex_metadata[1] = ["elsewhere.test/codex@" + _MANIFEST]
        assert (await client.get("/v1/runtime-artifacts/codex_app_server")).json()[
            "data"
        ] == {"artifact": None}
        open_metadata[3] = {
            "Labels": {**_OPEN_LABELS, "org.opencontainers.image.version": "1.0.0"}
        }
        assert (await client.get("/v1/runtime-artifacts/opencode")).json()["data"] == {
            "artifact": None
        }
        open_policy.current = lambda: False
        calls.clear()
        assert (await client.get("/v1/runtime-artifacts/opencode")).json()["data"] == {
            "artifact": None
        }
        assert calls == []
