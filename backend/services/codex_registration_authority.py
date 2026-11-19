"""App-issued Codex registration decisions over a private Linux Unix socket."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import socket
import stat
import struct
import sys
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

SOCKET_NAME = "codex-registration.sock"
_WIRE_LIMIT = 4096
_CONNECT_TIMEOUT = 2.0


@dataclass(frozen=True, slots=True, repr=False)
class _Grant:
    request_id: str
    digest: bytes
    check_live: Callable[[], Awaitable[bool]]


def _digest(scope: dict) -> bytes:
    raw = json.dumps(
        scope, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    ).encode()
    if len(raw) >= _WIRE_LIMIT:
        raise ValueError("Codex registration commitment exceeds its limit")
    return hashlib.sha256(raw).digest()


class CodexRegistrationAuthority:
    """Only the App can issue a commitment after verifying its own task lease."""

    def __init__(self, *, admit_scope: Callable[[dict], bool] | None = None) -> None:
        self._grants: dict[str, _Grant] = {}
        self._admit_scope = admit_scope

    def issue(self, scope: dict, check_live: Callable[[], Awaitable[bool]]) -> _Grant:
        if self._admit_scope is not None and not self._admit_scope(scope):
            raise ValueError("Codex registration scope is not deployment authorized")
        key = scope.get("request_id")
        if not isinstance(key, str) or key in self._grants:
            raise ValueError("Codex registration is already issued")
        grant = _Grant(key, _digest(scope), check_live)
        self._grants[key] = grant
        return grant

    def revoke(self, grant: _Grant) -> None:
        if self._grants.get(grant.request_id) is grant:
            self._grants.pop(grant.request_id)

    async def authorize(self, scope: dict) -> bool:
        key = scope.get("request_id")
        grant = self._grants.get(key) if isinstance(key, str) else None
        return (
            grant is not None
            and (self._admit_scope is None or self._admit_scope(scope))
            and _digest(scope) == grant.digest
            and await grant.check_live() is True
            and (self._admit_scope is None or self._admit_scope(scope))
            and self._grants.get(grant.request_id) is grant
        )

    @asynccontextmanager
    async def serve(
        self,
        root: Path,
        *,
        daemon_uid: int,
        daemon_gid: int,
        socket_group: int | None = None,
    ):
        """Create an explicit listener. The normal App entrypoint never calls this."""
        if sys.platform != "linux" or not hasattr(socket, "SO_PEERCRED"):
            raise RuntimeError(
                "Codex registration requires Linux Unix peer credentials"
            )
        if not root.is_absolute() or root.resolve(strict=True) != root:
            raise RuntimeError("Codex registration root is not canonical")
        group = daemon_gid if socket_group is None else socket_group
        root_state = root.lstat()
        if (
            not stat.S_ISDIR(root_state.st_mode)
            or root_state.st_uid != os.geteuid()
            or root_state.st_gid != group
            or stat.S_IMODE(root_state.st_mode) != 0o750
        ):
            raise RuntimeError("Codex registration root ownership is invalid")
        for ancestor in root.parents:
            metadata = ancestor.lstat()
            if (
                not stat.S_ISDIR(metadata.st_mode)
                or metadata.st_uid not in (0, root_state.st_uid)
                or (metadata.st_mode & 0o022 and not metadata.st_mode & stat.S_ISVTX)
            ):
                raise RuntimeError("Codex registration parent directory is unsafe")
        endpoint = root / SOCKET_NAME
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server = None
        bound: os.stat_result | None = None
        connections: set[asyncio.Task] = set()

        def same_files() -> bool:
            directory = root.lstat()
            current = endpoint.lstat()
            return (
                root.resolve(strict=True) == root
                and os.path.samestat(root_state, directory)
                and directory.st_uid == root_state.st_uid
                and directory.st_gid == root_state.st_gid
                and stat.S_IMODE(directory.st_mode) == 0o750
                and bound is not None
                and os.path.samestat(bound, current)
                and stat.S_ISSOCK(current.st_mode)
                and current.st_uid == root_state.st_uid
                and current.st_gid == group
                and stat.S_IMODE(current.st_mode) == 0o660
            )

        async def handle(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            task = asyncio.current_task()
            assert task is not None
            connections.add(task)
            try:
                peer = writer.get_extra_info("socket")
                packed = peer.getsockopt(
                    socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")
                )
                _, uid, gid = struct.unpack("3i", packed)
                if (uid, gid) != (daemon_uid, daemon_gid) or not same_files():
                    return
                async with asyncio.timeout(_CONNECT_TIMEOUT):
                    request = await reader.readline()
                    if not request.endswith(b"\n") or len(request) > _WIRE_LIMIT:
                        return
                    ask = json.loads(request)
                    allowed = (
                        isinstance(ask, dict)
                        and set(ask) == {"v", "scope"}
                        and type(ask["v"]) is int
                        and ask["v"] == 1
                        and isinstance(ask["scope"], dict)
                        and await self.authorize(ask["scope"])
                        and same_files()
                    )
                    writer.write(b"ALLOW\n" if allowed else b"DENY\n")
                    await writer.drain()
            except Exception:
                # A failed authority check publishes no grant or raw details.
                pass
            finally:
                writer.close()
                connections.discard(task)

        try:
            listener.bind(str(endpoint))
            bound = endpoint.lstat()
            os.chown(endpoint, -1, group)
            endpoint.chmod(0o660)
            if not same_files():
                raise RuntimeError(
                    "Codex registration socket failed its identity check"
                )
            server = await asyncio.start_unix_server(
                handle, sock=listener, limit=_WIRE_LIMIT
            )
            yield endpoint
        finally:
            self._grants.clear()
            if server is not None:
                server.close()
            listener.close()
            for task in tuple(connections):
                task.cancel()
            if connections:
                await asyncio.gather(*tuple(connections), return_exceptions=True)
            if server is not None:
                await server.wait_closed()
            if bound is not None:
                with suppress(FileNotFoundError):
                    if os.path.samestat(bound, endpoint.lstat()):
                        endpoint.unlink()
