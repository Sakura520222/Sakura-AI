"""Offline, fixture-only bridge from a CLI loopback HTTP request to a Unix socket."""

import asyncio
import os
import socket
import stat
import struct
import sys
from pathlib import Path

PORT = 7446
MAX_REQUEST_BYTES = 1024 * 1024
ENDPOINT = Path("/fixture-provider/request.sock")
DIAGNOSTIC_PREFIX = b"SAKURA_FIXTURE_STAGE="


def _stage(label):
    sys.stderr.buffer.write(DIAGNOSTIC_PREFIX + label.encode("ascii") + b"\n")
    sys.stderr.buffer.flush()


async def _drain_native_diagnostics(reader):
    """Classify startup errors without returning arbitrary native diagnostics."""
    signature = {
        b"sqlite_readonly": "native_sqlite_readonly",
        b"read-only file system": "native_readonly_filesystem",
        b"permission denied": "native_permission_denied",
        b"no such file": "native_file_missing",
        b"eacces": "native_permission_denied",
        b"enoent": "native_file_missing",
        b"out of memory": "native_out_of_memory",
    }
    seen = set()
    tail = b""
    while chunk := await reader.read(8192):
        text = tail + chunk.lower()
        for marker, stage in signature.items():
            if stage not in seen and marker in text:
                seen.add(stage)
                _stage(stage)
        tail = text[-32:]


def _guest_environment():
    keys = (
        "HOME",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "XDG_STATE_HOME",
        "XDG_CACHE_HOME",
        "OPENCODE_DISABLE_PROJECT_CONFIG",
        "OPENCODE_DISABLE_AUTOUPDATE",
        "OPENCODE_DISABLE_MODELS_FETCH",
        "OPENCODE_DISABLE_AUTOCOMPACT",
        "OPENCODE_DISABLE_LSP_DOWNLOAD",
        "OPENCODE_DISABLE_DEFAULT_PLUGINS",
        "OPENCODE_PERMISSION",
        "OPENCODE_CONFIG_CONTENT",
    )
    env = {key: os.environ[key] for key in keys}
    for key in keys[:5]:
        Path(env[key]).mkdir(parents=True, mode=0o700, exist_ok=True)
    env["PATH"] = "/usr/local/bin:/usr/bin:/bin"
    return env


async def read_loopback_request(reader):
    header = (await reader.readuntil(b"\r\n\r\n"))[:-4].split(b"\r\n")
    if header[0] != b"POST /v1/chat/completions HTTP/1.1":
        raise ValueError("fixture endpoint")
    fields = {}
    for field in header[1:]:
        name, separator, value = field.partition(b":")
        name = name.lower()
        if not separator or name in fields:
            raise ValueError("fixture header")
        fields[name] = value.strip()
    length = fields.get(b"content-length", b"")
    if (
        fields.get(b"host") != f"127.0.0.1:{PORT}".encode()
        or fields.get(b"content-type", b"").split(b";", 1)[0] != b"application/json"
        or fields.get(b"authorization") not in (None, b"Bearer sakura-loopback")
        or b"x-api-key" in fields
        or b"transfer-encoding" in fields
        or not length.isdigit()
        or len(length) > 7
        or not 0 < int(length) <= MAX_REQUEST_BYTES
    ):
        raise ValueError("fixture request")
    return await reader.readexactly(int(length))


async def serve(reader, writer):
    peer_writer = None
    response_started = False
    try:
        async with asyncio.timeout(8):
            body = await read_loopback_request(reader)
            _stage("loopback_request")
            meta = ENDPOINT.lstat()
            if (
                not stat.S_ISSOCK(meta.st_mode)
                or stat.S_IMODE(meta.st_mode) != 0o660
                or (meta.st_uid, meta.st_gid) != (0, 65532)
            ):
                raise ValueError("fixture socket identity")
            upstream, peer_writer = await asyncio.open_unix_connection(ENDPOINT)
            remote = peer_writer.get_extra_info("socket")
            _, uid, _ = struct.unpack(
                "3i", remote.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
            )
            if uid != 0:
                raise ValueError("fixture socket owner")
            _stage("fixture_peer_verified")
            peer_writer.write(struct.pack("!I", len(body)) + body)
            await peer_writer.drain()
        while True:
            async with asyncio.timeout(8):
                data = await upstream.read(65536)
            if not data:
                break
            response_started = True
            writer.write(data)
            await writer.drain()
    except (
        ValueError,
        OSError,
        TimeoutError,
        asyncio.IncompleteReadError,
        asyncio.LimitOverrunError,
    ):
        _stage("fixture_relay_failed")
        if not response_started:
            writer.write(
                b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
            )
            await writer.drain()
    finally:
        if peer_writer is not None:
            peer_writer.close()
            await peer_writer.wait_closed()
        writer.close()
        await writer.wait_closed()


async def main():
    _stage("guest_started")
    if (os.getuid(), os.getgid()) != (65532, 65532) or Path.cwd() != Path("/workspace"):
        _stage("guest_scope_rejected")
        return 1
    try:
        env = _guest_environment()
    except KeyError, OSError:
        _stage("guest_environment_failed")
        return 1
    _stage("guest_environment_ready")
    try:
        server = await asyncio.start_server(serve, "127.0.0.1", PORT, limit=8192)
    except OSError:
        _stage("guest_loopback_failed")
        return 1
    _stage("guest_loopback_ready")
    async with server:
        try:
            child = await asyncio.create_subprocess_exec(
                "/fixture/opencode",
                *sys.argv[1:],
                cwd="/workspace",
                env=env,
                stdin=sys.stdin,
                stdout=sys.stdout,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError:
            _stage("native_spawn_failed")
            return 1
        _stage("native_spawned")
        diagnostics = asyncio.create_task(_drain_native_diagnostics(child.stderr))
        try:
            exit_code = await child.wait()
            await diagnostics
            _stage(f"native_exit_{exit_code}")
            return exit_code
        finally:
            if child.returncode is None:
                child.kill()
                await child.wait()
            if not diagnostics.done():
                diagnostics.cancel()
                await asyncio.gather(diagnostics, return_exceptions=True)


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
