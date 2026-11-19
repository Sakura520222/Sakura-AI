"""Production Compose database credential contract."""

from __future__ import annotations

import os
import secrets
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

COMPOSE = Path("docker/docker-compose.prod.yml")
SOURCE_COMPOSE = Path("docker/docker-compose.yml")


def _compose(path=COMPOSE) -> dict:
    with path.open(encoding="utf-8") as handle:
        return yaml.safe_load(handle)


@pytest.mark.parametrize("path", [COMPOSE, SOURCE_COMPOSE])
def test_web_and_postgres_use_the_same_required_app_secret(path):
    compose = _compose(path)
    assert "name" not in compose
    services = compose["services"]
    web_environment = services["web"]["environment"]
    postgres = services["postgres"]

    required = "${SAKURA_DB_PASSWORD:?SAKURA_DB_PASSWORD must be set}"
    address = "postgres:5432" if path == COMPOSE else "127.0.0.1:15432"
    assert web_environment["DATABASE_URL"] == (
        f"postgresql+asyncpg://sakura:{required}@{address}/sakura_ai"
    )
    assert postgres["image"] == "postgres:17-alpine"
    assert postgres["environment"]["POSTGRES_PASSWORD"] == required
    assert postgres["environment"]["POSTGRES_INITDB_ARGS"] == (
        "--auth-local=peer --auth-host=scram-sha-256"
    )
    assert postgres["volumes"] == ["postgres_data:/var/lib/postgresql/data"]
    assert services["web"]["depends_on"]["postgres"]["condition"] == "service_healthy"
    assert "-U sakura -d sakura_ai" in postgres["healthcheck"]["test"][1]
    assert "mysql_data" not in compose["volumes"]
    assert "mysql" not in services
    assert "ports" not in postgres
    config_mount = (
        "postgres_config_data:/app/config"
        if path == COMPOSE
        else "../.deploy/postgres-source-config:/app/config"
    )
    assert config_mount in services["web"]["volumes"]
    assert (
        "ALTER ROLE postgres PASSWORD NULL"
        in compose["configs"]["postgres_app_init"]["content"]
    )


def test_production_compose_keeps_runtime_env_file_contract():
    web = _compose()["services"]["web"]
    assert web["env_file"] == [
        "${SAKURA_COMPOSE_SERVICE_ENV_FILE:-../.deploy/deployment.env}"
    ]
    text = COMPOSE.read_text(encoding="utf-8")
    assert "SAKURA_DB_PASSWORD must be set" in text
    assert "POSTGRES_PASSWORD: sakura-ai" not in text


def test_first_deploy_compose_uses_pending_service_env_file(tmp_path: Path):
    docker = shutil.which("docker")
    if docker is None:
        pytest.skip("Docker Compose is unavailable")

    compose_dir = tmp_path / "docker"
    deploy_dir = tmp_path / ".deploy"
    compose_dir.mkdir()
    deploy_dir.mkdir()
    compose_file = compose_dir / "docker-compose.prod.yml"
    shutil.copy2(COMPOSE, compose_file)
    pending = deploy_dir / ".deployment.env.pending-test"
    pending.write_text(
        "\n".join(
            (
                "SAKURA_DEPLOY_MODE=image",
                "COMPOSE_PROJECT_NAME=sakura-ai",
                f"SAKURA_DB_PASSWORD={'0' * 64}",
                "SAKURA_AI_IMAGE=ghcr.io/sakura520222/sakura-ai:v3.2.0",
                f"SAKURA_SANDBOX_WORKSPACE_ROOT={tmp_path / 'workplace'}",
                "",
            )
        ),
        encoding="utf-8",
    )
    environment = {
        **os.environ,
        "SAKURA_COMPOSE_SERVICE_ENV_FILE": str(pending),
    }
    result = subprocess.run(
        [
            docker,
            "compose",
            "--env-file",
            str(pending),
            "--project-name",
            "sakura-ai",
            "-f",
            str(compose_file),
            "config",
            "--format",
            "json",
        ],
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert not (deploy_dir / "deployment.env").exists()
    assert result.returncode == 0, result.stderr


def test_native_postgres_compose_bootstrap_and_restart(tmp_path: Path):
    """Use only a disposable project, private network and newly generated secret."""
    if os.environ.get("SAKURA_POSTGRES_COMPOSE_TEST") != "1":
        pytest.skip(
            "Set SAKURA_POSTGRES_COMPOSE_TEST=1 on an isolated Docker test host"
        )
    docker = shutil.which("docker")
    assert docker is not None, "Docker Compose is required for this opt-in test"
    project = f"sakura-postgres-smoke-{secrets.token_hex(6)}"
    compose = _compose()
    compose["services"]["postgres"]["container_name"] = project
    compose_file = tmp_path / "compose.yml"
    compose_file.write_text(yaml.safe_dump(compose), encoding="utf-8")
    env_file = tmp_path / "deployment.env"
    env_file.write_text(
        f"SAKURA_DB_PASSWORD={secrets.token_hex(32)}\n"
        f"SAKURA_SANDBOX_WORKSPACE_ROOT={tmp_path.as_posix()}/workplace\n",
        encoding="utf-8",
    )
    env_file.chmod(0o600)
    command = [
        docker,
        "compose",
        "--env-file",
        str(env_file),
        "--project-name",
        project,
        "-f",
        str(compose_file),
    ]
    environment = {**os.environ, "SAKURA_COMPOSE_SERVICE_ENV_FILE": str(env_file)}
    environment.pop("SAKURA_DB_PASSWORD", None)

    def run(*args):
        return subprocess.run(
            [*command, *args],
            env=environment,
            capture_output=True,
            text=True,
            timeout=180,
            check=True,
        ).stdout.strip()

    def sql(statement, *, as_app=True):
        if as_app:
            return run(
                "exec",
                "-T",
                "postgres",
                "sh",
                "-ec",
                'PGPASSWORD="$POSTGRES_PASSWORD" exec psql -X -w -h 127.0.0.1 -U sakura -d sakura_ai -Atqc "$1"',
                "psql",
                statement,
            )
        return run(
            "exec",
            "-T",
            "-u",
            "postgres",
            "postgres",
            "psql",
            "-X",
            "-w",
            "-U",
            "postgres",
            "-d",
            "sakura_ai",
            "-Atqc",
            statement,
        )

    try:
        run("up", "-d", "--wait", "postgres")
        assert sql("SHOW server_version_num").startswith("17")
        assert sql("SELECT count(*) FROM pg_tables WHERE schemaname='public'") == "0"
        assert (
            sql(
                "SELECT rolpassword IS NULL FROM pg_authid WHERE rolname='postgres'",
                as_app=False,
            )
            == "t"
        )
        assert (
            sql(
                "SELECT rolsuper, rolcreatedb, rolcreaterole, rolreplication FROM pg_roles WHERE rolname=current_user"
            )
            == "f|f|f|f"
        )
        sql("CREATE TABLE smoke (id integer); INSERT INTO smoke VALUES (745)")
        run("stop", "postgres")
        run("up", "-d", "--wait", "postgres")
        assert sql("SELECT id FROM smoke") == "745"
    finally:
        run("down", "--volumes")
