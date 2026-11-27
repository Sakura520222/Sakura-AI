from __future__ import annotations

import errno
import math
import os
import signal
import socket
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from sakura_ai_sandboxer.config import (
    MIN_VERSIONED_ENVELOPE_BYTES,
    SandboxdConfig,
    canonicalize_socket_path,
)
from sakura_ai_sandboxer.server import validate_socket_filesystem


@pytest.mark.parametrize(
    "value",
    [
        "relative/sandbox.sock",
        "/run/sakura-ai-sandbox/../sakura-ai-sandboxd.sock",
        "/run/./sakura-ai-sandbox/sandboxd.sock",
        "/run/sakura-ai/updater.sock",
        "/run/sakura-ai/alias/anything.sock",
    ],
)
def test_socket_path_rejects_relative_alias_and_updater_namespace(value):
    with pytest.raises(ValueError):
        canonicalize_socket_path(value)


def test_socket_root_is_an_independent_lexical_boundary(tmp_path: Path):
    root = tmp_path / "sandbox-root"
    socket_path = root / "sandboxd.sock"
    config = SandboxdConfig(socket_path=socket_path, socket_root=root)
    assert config.socket_path.endswith("/sandboxd.sock")
    assert config.socket_root.endswith("/sandbox-root")

    with pytest.raises(ValueError):
        SandboxdConfig(
            socket_path=tmp_path / "other-root" / "sandboxd.sock",
            socket_root=root,
        )


def test_server_rejects_existing_parent_symlink_or_reparse(monkeypatch, tmp_path: Path):
    root = tmp_path / "sandbox-root"
    root.mkdir()
    config = SandboxdConfig(socket_path=root / "sandboxd.sock", socket_root=root)

    from sakura_ai_sandboxer import server

    monkeypatch.setattr(server, "_is_link_or_reparse", lambda path: path == root)
    with pytest.raises(RuntimeError, match="symlink or reparse"):
        validate_socket_filesystem(config)


@pytest.mark.skipif(sys.platform != "linux", reason="Requires a Linux Unix listener")
def test_failed_bind_keeps_the_existing_listener():
    from sakura_ai_sandboxer import server

    with TemporaryDirectory(prefix="sakura-sock-") as directory:
        path = Path(directory) / "sandboxd.sock"
        config = SandboxdConfig(socket_path=path, socket_root=path.parent)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as original:
            original.bind(str(path))
            original.listen()
            identity = path.lstat()
            with pytest.raises(OSError) as error:
                server._bind_secure_socket(config, path)
            assert error.value.errno == errno.EADDRINUSE
            assert os.path.samestat(path.lstat(), identity)


@pytest.mark.skipif(sys.platform != "linux", reason="Requires a Linux Unix listener")
def test_server_cleans_up_its_socket_on_graceful_sigterm():
    from sakura_ai_sandboxer import server

    source = r"""
import os
import sys
from pathlib import Path

from fastapi import FastAPI
from sakura_ai_sandboxer import server
from sakura_ai_sandboxer.config import SandboxdConfig

path = Path(sys.argv[1])
server.create_deployment_app = lambda config: FastAPI()
server.serve(SandboxdConfig(
    socket_path=path, socket_root=path.parent,
    socket_owner=os.getuid(), socket_group=os.getgid(),
))
"""
    package_root = Path(server.__file__).resolve().parents[1]
    env = os.environ | {"PYTHONPATH": str(package_root)}
    with TemporaryDirectory(prefix="sakura-sock-") as directory:
        path = Path(directory) / "sandboxd.sock"
        with subprocess.Popen(
            [sys.executable, "-c", source, str(path)],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ) as process:
            try:
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    assert process.poll() is None
                    with (
                        suppress(OSError),
                        socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client,
                    ):
                        client.settimeout(0.25)
                        client.connect(str(path))
                        client.sendall(b"GET / HTTP/1.0\r\n\r\n")
                        if client.recv(64):
                            break
                    time.sleep(0.05)
                else:
                    pytest.fail("sandboxd did not accept requests")
                process.terminate()
                assert process.wait(timeout=10) in (0, 128 + signal.SIGTERM)
                assert not path.exists()
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()


def test_daemon_config_rejects_non_finite_deadline_settings():
    with pytest.raises(ValueError, match="finite"):
        SandboxdConfig(timeout_seconds=math.inf)
    with pytest.raises(ValueError, match="finite"):
        SandboxdConfig(request_ledger_ttl_seconds=math.nan)


def test_daemon_config_rejects_response_budget_below_versioned_envelope():
    with pytest.raises(ValueError, match="minimum versioned envelope"):
        SandboxdConfig(max_output_bytes=1, max_response_bytes=1)


@pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf, 1.0, True, False])
def test_daemon_config_rejects_non_integer_byte_limits(value):
    with pytest.raises(ValueError):
        SandboxdConfig(max_output_bytes=value)
    with pytest.raises(ValueError):
        SandboxdConfig(max_output_bytes=1, max_response_bytes=value)


def test_daemon_config_accepts_integer_byte_limit_boundaries():
    config = SandboxdConfig(
        max_output_bytes=64 * 1024 * 1024,
        max_response_bytes=128 * 1024 * 1024,
    )
    assert config.max_output_bytes == 64 * 1024 * 1024
    assert config.max_response_bytes == 128 * 1024 * 1024
    minimum = SandboxdConfig(
        max_output_bytes=1,
        max_response_bytes=MIN_VERSIONED_ENVELOPE_BYTES,
    )
    assert minimum.max_response_bytes == MIN_VERSIONED_ENVELOPE_BYTES


def test_socket_permissions_are_independent_and_exact():
    config = SandboxdConfig()
    assert config.socket_owner == 0
    assert config.socket_group == 9473
    assert config.socket_group != 9472
    assert config.socket_mode == 0o660


def test_socket_permissions_cannot_reuse_updater_group_or_widen_mode():
    with pytest.raises(ValueError, match="independent"):
        SandboxdConfig(socket_group=9472)
    with pytest.raises(ValueError, match="exactly 0660"):
        SandboxdConfig(socket_mode=0o666)
