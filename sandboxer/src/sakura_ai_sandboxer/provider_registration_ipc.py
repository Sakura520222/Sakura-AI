"""Fail-closed sandboxd client for the App registration authority."""

from __future__ import annotations

import asyncio
import json
import socket
import stat
import struct
import sys
from pathlib import Path

from .managed_provider_broker import RegisteredProviderStart

_SOCKET_NAME = "codex-registration.sock"
_TIMEOUT = 2.0
_MAX_REQUEST_BYTES = 4096


class UnixProviderAuthorizer:
    """Pin the already running App listener by inode, owner and kernel peer."""

    def __init__(
        self, root: Path, *, app_uid: int, app_gid: int, socket_group: int | None = None
    ) -> None:
        if sys.platform != "linux" or not hasattr(socket, "SO_PEERCRED"):
            raise RuntimeError(
                "Codex registration requires Linux Unix peer credentials"
            )
        self._root = root
        self._endpoint = root / _SOCKET_NAME
        self._app_uid, self._app_gid = app_uid, app_gid
        self._socket_group = app_gid if socket_group is None else socket_group
        self._pinned = self._snapshot()

    def _snapshot(self) -> tuple[tuple[int, int], tuple[int, int]]:
        if (
            not self._root.is_absolute()
            or self._root.resolve(strict=True) != self._root
        ):
            raise RuntimeError("Codex registration socket root is not canonical")
        for ancestor in self._root.parents:
            metadata = ancestor.lstat()
            if (
                not stat.S_ISDIR(metadata.st_mode)
                or metadata.st_uid not in (0, self._app_uid)
                or (metadata.st_mode & 0o022 and not metadata.st_mode & stat.S_ISVTX)
            ):
                raise RuntimeError("Codex registration socket parent is unsafe")
        directory, endpoint = self._root.lstat(), self._endpoint.lstat()
        if (
            not stat.S_ISDIR(directory.st_mode)
            or not stat.S_ISSOCK(endpoint.st_mode)
            or directory.st_uid != self._app_uid
            or endpoint.st_uid != self._app_uid
            or directory.st_gid != self._socket_group
            or endpoint.st_gid != self._socket_group
            or stat.S_IMODE(directory.st_mode) != 0o750
            or stat.S_IMODE(endpoint.st_mode) != 0o660
        ):
            raise RuntimeError("Codex registration socket identity is invalid")
        return (directory.st_dev, directory.st_ino), (endpoint.st_dev, endpoint.st_ino)

    async def __call__(self, scope: RegisteredProviderStart) -> bool:
        try:
            if self._snapshot() != self._pinned:
                return False
            payload = (
                json.dumps(
                    {"v": 1, "scope": scope.model_dump(mode="json", exclude_none=True)},
                    separators=(",", ":"),
                    ensure_ascii=True,
                    allow_nan=False,
                ).encode()
                + b"\n"
            )
            if len(payload) > _MAX_REQUEST_BYTES:
                return False
            async with asyncio.timeout(_TIMEOUT):
                reader, writer = await asyncio.open_unix_connection(
                    self._endpoint, limit=16
                )
                try:
                    peer = writer.get_extra_info("socket")
                    packed = peer.getsockopt(
                        socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")
                    )
                    _, uid, gid = struct.unpack("3i", packed)
                    if (uid, gid) != (
                        self._app_uid,
                        self._app_gid,
                    ) or self._snapshot() != self._pinned:
                        return False
                    writer.write(payload)
                    await writer.drain()
                    return (
                        await reader.readline() == b"ALLOW\n"
                        and self._snapshot() == self._pinned
                    )
                finally:
                    writer.close()
        except OSError, ValueError, RuntimeError:
            return False
