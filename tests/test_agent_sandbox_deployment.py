"""Static deployment contracts for the independent Agent sandbox daemon."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).parents[1]
COMPOSE_FILES = (
    ROOT / "docker" / "docker-compose.yml",
    ROOT / "docker" / "docker-compose.prod.yml",
)


def _volumes(service: dict[str, object]) -> list[dict[str, object]]:
    return [item for item in service.get("volumes", []) if isinstance(item, dict)]


@pytest.mark.parametrize("compose_file", COMPOSE_FILES)
def test_web_receives_only_readonly_independent_sandbox_socket(compose_file: Path):
    config = yaml.safe_load(compose_file.read_text(encoding="utf-8"))
    web = config["services"]["web"]
    groups = {str(value) for value in web.get("group_add", [])}
    assert "9472" in groups  # Host Updater compatibility contract remains.
    assert "9473" in groups  # Independent sandboxd group.
    assert groups != {"9472"}

    mounts = _volumes(web)
    sandbox_mounts = [
        mount
        for mount in mounts
        if mount.get("target") == "/run/sakura-ai-sandbox"
    ]
    assert sandbox_mounts == [
        {
            "type": "bind",
            "source": "/run/sakura-ai-sandbox",
            "target": "/run/sakura-ai-sandbox",
            "read_only": True,
        }
    ]


@pytest.mark.parametrize("compose_file", COMPOSE_FILES)
def test_no_compose_service_receives_docker_api_socket(compose_file: Path):
    config = yaml.safe_load(compose_file.read_text(encoding="utf-8"))
    for service in config["services"].values():
        for mount in _volumes(service):
            assert "docker.sock" not in str(mount.get("source", ""))
            assert "docker.sock" not in str(mount.get("target", ""))


def test_production_workspace_is_host_bind_not_named_volume():
    config = yaml.safe_load(
        (ROOT / "docker" / "docker-compose.prod.yml").read_text(encoding="utf-8")
    )
    web_mounts = _volumes(config["services"]["web"])
    assert {
        "type": "bind",
        "source": "${SAKURA_SANDBOX_WORKSPACE_ROOT:?SAKURA_SANDBOX_WORKSPACE_ROOT must be provided by start.sh}",
        "target": "/app/workplace",
    } in web_mounts
    assert all(
        not (isinstance(item, str) and "workplace_data" in item)
        for item in config.get("volumes", {})
    )


def test_docker_mounts_current_logs_and_skills_with_stable_application_paths():
    source, production = [
        yaml.safe_load(path.read_text(encoding="utf-8")) for path in COMPOSE_FILES
    ]
    source_mounts = source["services"]["web"]["volumes"]
    assert "../.deploy/postgres-source-logs:/app/logs" in source_mounts
    assert "../.deploy/postgres-source-skills:/app/Skills" in source_mounts
    assert "../logs:/app/logs" not in source_mounts
    assert "../Skills:/app/Skills" not in source_mounts
    production_mounts = production["services"]["web"]["volumes"]
    assert "postgres_logs_data:/app/logs" in production_mounts
    assert "postgres_skills_data:/app/Skills" in production_mounts
    assert {"postgres_logs_data", "postgres_skills_data"} <= production["volumes"].keys()
    assert {"logs_data", "skills_data"}.isdisjoint(production["volumes"])


def test_runner_and_daemon_images_are_separate_and_hardened():
    runner = (ROOT / "docker" / "Dockerfile.agent-sandbox").read_text(encoding="utf-8")
    daemon = (ROOT / "docker" / "Dockerfile.sandboxd").read_text(encoding="utf-8")
    assert "USER 65532:65532" in runner
    assert "docker.sock" not in runner
    assert "docker-cli" not in runner
    assert re.search(
        r"^FROM docker:29-cli@sha256:[0-9a-f]{64} AS docker-cli$",
        daemon,
        re.MULTILINE,
    )
    assert "COPY --from=docker-cli /usr/local/bin/docker /usr/bin/docker" in daemon
    assert "com.sakura-ai.component=\"sandboxd\"" in daemon
    assert runner != daemon


def test_start_script_has_independent_fail_closed_lifecycle():
    script = (ROOT / "start.sh").read_text(encoding="utf-8")
    for symbol in (
        "ensure_sandboxd_running",
        "sandbox_health_ready",
        "sandbox_identity_matches",
        "sandbox_stop",
        "sandbox_uninstall",
        "cmd_sandbox()",
        "SANDBOX_GID=\"${SANDBOX_GID:-9473}\"",
        "--socket-mode 0660",
        "--mount \"type=bind,src=/var/run/docker.sock,dst=/var/run/docker.sock\"",
        "SAKURA_AGENT_RUNNER_IMAGE_DIGEST",
        "SAKURA_SANDBOX_EGRESS_NETWORK",
        "--egress-network \"$SANDBOX_EGRESS_NETWORK\"",
    ):
        assert symbol in script
    assert "SANDBOX_GID=\"${SANDBOX_GID:-9472}\"" not in script
    assert script.index("ensure_sandboxd_running \"$prod\"") < script.index(
        "$COMPOSE up -d"
    )
    assert "workspace_root" in script
    assert "instance_id" in script


def test_named_egress_is_checked_by_startup_and_sandboxd_before_ready():
    start = (ROOT / "start.sh").read_text(encoding="utf-8")
    runtime = (ROOT / "sandboxer" / "src" / "sakura_ai_sandboxer" / "docker_runtime.py").read_text(encoding="utf-8")
    app = (ROOT / "sandboxer" / "src" / "sakura_ai_sandboxer" / "app.py").read_text(encoding="utf-8")
    assert 'docker network inspect "$SANDBOX_EGRESS_NETWORK"' in start
    assert '"network",\n                "inspect"' in runtime
    assert "validate_egress_network" in app
    assert "service.mark_runtime_ready()" in app


def test_backend_and_sandbox_runtime_share_backend_specific_venv_contract():
    """Dependency admission and Docker execution must target sandbox venv."""

    service = (ROOT / "backend" / "services" / "agent_team" / "git_workspace_service.py").read_text(
        encoding="utf-8"
    )
    runtime = (ROOT / "sandboxer" / "src" / "sakura_ai_sandboxer" / "docker_runtime.py").read_text(
        encoding="utf-8"
    )

    assert "python -m venv --copies /workspace/.venv/sandbox" in service
    assert 'pip_cmd = "/workspace/.venv/sandbox/bin/pip"' in service
    assert 'CONTAINER_SANDBOX_VENV = f"{CONTAINER_WORKSPACE}/.venv/sandbox"' in runtime
    assert 'f"{CONTAINER_SANDBOX_VENV}/bin:/usr/local/sbin' in runtime
    assert 'f"VIRTUAL_ENV={CONTAINER_SANDBOX_VENV}"' in runtime


def test_production_compose_injects_sandbox_identity_contract():
    config = yaml.safe_load(
        (ROOT / "docker" / "docker-compose.prod.yml").read_text(encoding="utf-8")
    )
    environment = config["services"]["web"]["environment"]
    assert environment["AGENT_TEAM_SANDBOX_RUNTIME"] == "${SAKURA_SANDBOX_RUNTIME:-docker}"
    assert environment["AGENT_TEAM_SANDBOX_RUNNER_IMAGE_DIGEST"] == (
        "${SAKURA_AGENT_RUNNER_IMAGE_DIGEST:-}"
    )
    assert environment["AGENT_TEAM_SANDBOX_EXPECTED_INSTANCE_ID"] == (
        "${SAKURA_SANDBOX_INSTANCE_ID:-}"
    )
    assert environment["AGENT_TEAM_SANDBOX_EXPECTED_WORKSPACE_ROOT"] == (
        "${SAKURA_SANDBOX_WORKSPACE_ROOT:?SAKURA_SANDBOX_WORKSPACE_ROOT must be provided by start.sh}"
    )


def test_standalone_source_compose_resolves_absolute_workspace_identity(tmp_path: Path):
    """The source fallback must satisfy sandboxd's host-path admission gate."""

    docker = shutil.which("docker")
    if docker is None:
        pytest.skip("Docker is unavailable")

    # Compose merges stdin overrides with the file configuration, so an
    # ``env_file: []`` override cannot remove the source file's deployment
    # env_file.  Build the smallest source-checkout layout in tmp_path
    # instead; this keeps the probe independent from a developer's runtime
    # .deploy state and from a clean checkout that has no deployment.env.
    temp_root = tmp_path
    (temp_root / "docker").mkdir()
    (temp_root / ".deploy").mkdir()
    env_file = temp_root / ".deploy" / "deployment.env"
    env_file.write_text(
        f"SAKURA_DB_PASSWORD={'a' * 64}\n",
        encoding="utf-8",
    )
    compose_file = temp_root / "docker" / "docker-compose.yml"
    shutil.copy2(ROOT / "docker" / "docker-compose.yml", compose_file)

    environment = os.environ.copy()
    environment.pop("SAKURA_SANDBOX_WORKSPACE_ROOT", None)
    environment.pop("SAKURA_DB_PASSWORD", None)
    environment.pop("COMPOSE_FILE", None)
    environment["PWD"] = str(temp_root)
    result = subprocess.run(
        [
            docker,
            "compose",
            "--env-file",
            str(env_file),
            "-f",
            str(compose_file),
            "config",
            "--format",
            "json",
        ],
        cwd=temp_root,
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert result.returncode == 0, result.stderr
    config = json.loads(result.stdout)
    web = config["services"]["web"]
    expected = web["environment"]["AGENT_TEAM_SANDBOX_EXPECTED_WORKSPACE_ROOT"]
    workspace_mount = next(
        mount
        for mount in _volumes(web)
        if mount.get("target") == "/app/workplace"
    )
    assert Path(expected).is_absolute()
    assert workspace_mount["source"] == expected
    assert Path(expected).resolve() == (temp_root / ".deploy" / "postgres-workplace").resolve()
    mounts = {mount["target"]: mount["source"] for mount in _volumes(web)}
    assert Path(mounts["/app/logs"]) == temp_root / ".deploy" / "postgres-source-logs"
    assert Path(mounts["/app/Skills"]) == temp_root / ".deploy" / "postgres-source-skills"


def test_standalone_source_compose_honors_explicit_absolute_workspace_override(
    tmp_path: Path,
):
    """An explicit absolute workspace remains stable from an external cwd."""

    docker = shutil.which("docker")
    if docker is None:
        pytest.skip("Docker is unavailable")

    temp_root = tmp_path / "source"
    external_cwd = tmp_path / "external-cwd"
    explicit_workspace = tmp_path / "explicit-workplace"
    (temp_root / "docker").mkdir(parents=True)
    (temp_root / ".deploy").mkdir()
    external_cwd.mkdir()
    explicit_workspace.mkdir()
    env_file = temp_root / ".deploy" / "deployment.env"
    env_file.write_text(
        f"SAKURA_DB_PASSWORD={'a' * 64}\n",
        encoding="utf-8",
    )
    compose_file = temp_root / "docker" / "docker-compose.yml"
    shutil.copy2(ROOT / "docker" / "docker-compose.yml", compose_file)

    environment = os.environ.copy()
    environment.pop("SAKURA_DB_PASSWORD", None)
    environment.pop("COMPOSE_FILE", None)
    environment["PWD"] = str(external_cwd)
    environment["SAKURA_SANDBOX_WORKSPACE_ROOT"] = str(explicit_workspace)
    result = subprocess.run(
        [
            docker,
            "compose",
            "--env-file",
            str(env_file),
            "-f",
            str(compose_file),
            "config",
            "--format",
            "json",
        ],
        cwd=external_cwd,
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert result.returncode == 0, result.stderr
    config = json.loads(result.stdout)
    web = config["services"]["web"]
    expected = web["environment"]["AGENT_TEAM_SANDBOX_EXPECTED_WORKSPACE_ROOT"]
    workspace_mount = next(
        mount
        for mount in _volumes(web)
        if mount.get("target") == "/app/workplace"
    )
    assert expected == str(explicit_workspace)
    assert workspace_mount["source"] == expected


@pytest.mark.parametrize("compose_file", COMPOSE_FILES)
def test_compose_workspace_source_and_backend_expected_identity_are_same(compose_file: Path):
    config = yaml.safe_load(compose_file.read_text(encoding="utf-8"))
    web = config["services"]["web"]
    expected = web["environment"]["AGENT_TEAM_SANDBOX_EXPECTED_WORKSPACE_ROOT"]
    workspace_mounts = [
        mount for mount in _volumes(web) if mount.get("target") == "/app/workplace"
    ]
    assert len(workspace_mounts) == 1
    assert workspace_mounts[0]["source"] == expected
    assert "SAKURA_SANDBOX_WORKSPACE_ROOT" in expected
    start = (ROOT / "start.sh").read_text(encoding="utf-8")
    assert 'workspace_root="$SANDBOX_WORKSPACE_ROOT"' in start
    assert '--workspace-root "$SANDBOX_WORKSPACE_ROOT"' in start


def test_start_script_requires_both_production_digests_and_structured_identity():
    script = (ROOT / "start.sh").read_text(encoding="utf-8")
    assert "SAKURA_SANDBOXD_IMAGE_DIGEST" in script
    assert "production sandbox requires SAKURA_SANDBOXD_IMAGE_DIGEST=NAME@sha256:<64>" in script
    assert "production sandbox requires SAKURA_AGENT_RUNNER_IMAGE_DIGEST=NAME@sha256:<64>" in script
    assert "--label \"ai.sakura.protocol-version=$SANDBOX_PROTOCOL_VERSION\"" in script
    assert "--label \"ai.sakura.runner-image-digest=$runner_ref\"" in script
    assert "--label ai.sakura.managed-by=sandboxd-daemon" in script
    assert '--runner-image "$SANDBOX_RUNNER_IMAGE"' in script
    assert '--runner-image-digest "$SANDBOX_RUNNER_DIGEST"' in script
    assert "sandbox_container_matches_expected" in script
    assert "sandbox_cleanup_known_container" in script
    assert "set(data) != required" in script
    assert "sandbox_fetch_release_digests" in script
    assert "agent-sandbox-manifest.json" in script
    assert "sandbox_ensure_production_digests" in script
    assert "SAKURA_SANDBOX_WORKSPACE_ROOT" in script
    assert 'ai.sakura.egress-network=$SANDBOX_EGRESS_NETWORK' in script


def test_source_and_registry_image_reference_contracts_are_distinct():
    script = (ROOT / "start.sh").read_text(encoding="utf-8")
    assert "docker image inspect --format '{{.Id}}' \"$SANDBOX_IMAGE\"" in script
    assert "docker image inspect --format '{{.Id}}' \"$SANDBOX_RUNNER_IMAGE\"" in script
    assert "sandbox_registry_digest_is_safe" in script
    assert 'sandbox_pull_image "sandboxd" "$daemon_ref"' in script
    assert 'sandbox_pull_image "Agent runner" "$runner_ref"' in script


def test_upgrade_and_create_failure_paths_are_fail_closed_and_bounded():
    script = (ROOT / "start.sh").read_text(encoding="utf-8")
    # Existing containers are compared before the early healthy return, and
    # drift goes through exact-ID stop/rm instead of restarting stale config.
    assert "sandbox_container_matches_expected \"$id\" \"$instance\" \"$daemon_ref\" \"$runner_ref\"" in script
    assert "sandbox_cleanup_known_container \"$id\"" in script
    assert "docker start \"$id\"" in script
    # Expected-identity startup failures retain a stopped container for logs;
    # untrusted or drifted identities still go through exact-ID cleanup.
    assert "if ! \"${run_args[@]}\" >/dev/null; then" in script
    assert "if id=$(sandbox_container_id_from_name \"$instance\"); then" in script
    assert "sandbox_retain_failed_container \"$id\" || true" in script
    assert "sandbox_cleanup_known_container \"$id\" || true" in script
    assert "sandbox_stop_known_container" in script


def test_controller_label_is_disjoint_from_runner_orphan_recovery_label():
    start_script = (ROOT / "start.sh").read_text(encoding="utf-8")
    runtime = (
        ROOT / "sandboxer" / "src" / "sakura_ai_sandboxer" / "docker_runtime.py"
    ).read_text(encoding="utf-8")
    assert "--label ai.sakura.managed-by=sandboxd-daemon" in start_script
    assert 'SERVICE_LABEL = "ai.sakura.managed-by=sandboxd"' in runtime
    assert "sandboxd-daemon" not in runtime


def test_state_missing_recovery_uses_exact_name_and_structured_labels():
    script = (ROOT / "start.sh").read_text(encoding="utf-8")
    assert "sandbox_recover_missing_state_instance" in script
    assert "--no-trunc --filter \"name=^/${SANDBOX_CONTAINER_NAME}$\"" in script
    assert "labels[\"ai.sakura.managed-by\"]" in script
    assert "labels[\"ai.sakura.instance-id\"]" in script
    assert "labels[\"ai.sakura.protocol-version\"]" in script
    assert "re.fullmatch(r\"sandbox-[a-z0-9-]{8,55}\", instance)" in script
    assert "rm -f -- \"$SANDBOX_CONTAINER_ID_FILE\" \"$SANDBOX_IDENTITY_FILE\" \"$SANDBOX_INSTANCE_ID_FILE\"" in script


def test_sandboxd_base_python_is_digest_pinned_and_release_manifest_carries_both():
    web = (ROOT / "docker" / "Dockerfile").read_text(encoding="utf-8")
    daemon = (ROOT / "docker" / "Dockerfile.sandboxd").read_text(encoding="utf-8")
    image = r"(python:3\.14-slim-trixie@sha256:[0-9a-f]{64})"
    runtime = re.search(rf"^FROM {image} AS runtime$", web, re.MULTILINE)
    assert runtime is not None
    assert re.findall(rf"^FROM {image}(?: AS builder)?$", daemon, re.MULTILINE) == [
        runtime[1],
        runtime[1],
    ]
    release = (ROOT / ".github/workflows/release-on-pr-merge.yml").read_text(encoding="utf-8")
    assert "publish-stable-sandbox.outputs.sandboxd_digest" in release
    assert "publish-stable-sandbox.outputs.runner_digest" in release
    assert '"sandboxd_image"' in release
    assert '"runner_image"' in release
    assert "agent-sandbox-manifest.json" in release
    assert '"manifest":"agent-sandbox"' in release
    assert '"sandbox":{"sandboxd_image"' not in release
    assert 'cp -r sandboxer "$RELEASE_DIR/"' in release
    assert 'echo "- sandboxer/ (sandboxd source)"' in release


def test_start_script_is_bash_valid_when_bash_is_available():
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash is unavailable on this host")
    result = subprocess.run(
        [bash, "-n", "start.sh"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_sandbox_workflow_builds_both_images_and_has_immutable_output():
    quality = (ROOT / ".github/workflows/sandbox-quality.yml").read_text(encoding="utf-8")
    publish = (ROOT / ".github/workflows/sandbox-publish.yml").read_text(encoding="utf-8")
    assert "sandboxer/tests -q" in quality
    assert "sakura-ai-agent-runner:ci" in quality
    assert "SAKURA_AGENT_RUNNER_IMAGE_DIGEST" in publish or "runner_digest" in publish
    assert "Dockerfile.sandboxd" in publish
    assert "Dockerfile.agent-sandbox" in publish
    assert "push-by-digest=true" in publish
    assert "steps.sandboxd.outputs.digest" in publish
    assert "steps.runner.outputs.digest" in publish
    assert "@sha256" in publish or "digest" in publish
    assert "Resolve immutable runner image ID" in quality
    assert "SAKURA_SANDBOX_DOCKER_INTEGRATION: '1'" in quality
    assert "SAKURA_AGENT_RUNNER_IMAGE_DIGEST" in quality
    assert 'venv="$RUNNER_TEMP/sandboxer-quality-venv"' in quality
    assert 'UV_PROJECT_ENVIRONMENT="$venv" uv sync --locked' in quality
    assert 'SANDBOXER_QUALITY_PYTHON=$venv/bin/python' in quality
    assert 'SANDBOXER_QUALITY_RUFF=$venv/bin/ruff' in quality
    assert '"$SANDBOXER_QUALITY_PYTHON" -m pytest sandboxer/tests/integration/' in quality
    assert "sudo --preserve-env=SAKURA_SANDBOX_DOCKER_INTEGRATION,SAKURA_AGENT_RUNNER_IMAGE_DIGEST" in quality
    assert "sudo --preserve-env=PATH" not in quality
    assert "-v /var/run/docker.sock:/var/run/docker.sock" not in quality
    assert "unexpectedly skipped" in quality


@pytest.mark.parametrize("digest", ["sha256:" + "a" * 64, "invalid", ""])
def test_sandbox_publish_consumes_validated_build_output_digests(tmp_path: Path, digest):
    """The publication join consumes immutable build output, never mutable aliases."""
    publish = yaml.safe_load(
        (ROOT / ".github/workflows/sandbox-publish.yml").read_text(encoding="utf-8")
    )
    inspect_step = next(step for step in publish["jobs"]["publish"]["steps"] if step.get("id") == "inspect")
    script = inspect_step["run"].replace(
        "${{ steps.sandboxd.outputs.digest }}", digest
    ).replace("${{ steps.runner.outputs.digest }}", digest)
    bash = shutil.which("bash")
    if bash is None or os.name != "posix":
        pytest.skip("the workflow shell contract requires a POSIX bash")

    environment = os.environ.copy()
    environment.update(
        {
            "SANDBOXD_REPOSITORY": "ghcr.io/example/sandboxd",
            "RUNNER_REPOSITORY": "ghcr.io/example/runner",
            "GITHUB_OUTPUT": str(tmp_path / "github-output"),
            "GITHUB_STEP_SUMMARY": str(tmp_path / "github-summary"),
        }
    )
    result = subprocess.run(
        [bash, "-c", script],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    if not digest.startswith("sha256:"):
        assert result.returncode != 0
        assert not (tmp_path / "agent-sandbox-digests.txt").exists()
        return
    assert result.returncode == 0, result.stderr
    github_output = (tmp_path / "github-output").read_text(encoding="utf-8")
    assert "sandboxd_digest=sha256:" in github_output
    assert "runner_digest=sha256:" in github_output
    digest_record = (tmp_path / "agent-sandbox-digests.txt").read_text(
        encoding="utf-8"
    )
    assert digest_record.count("@sha256:" + "a" * 64) == 2
