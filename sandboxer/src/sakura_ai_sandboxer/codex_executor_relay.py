"""Connect one controller WebSocket to a task-private Codex exec-server STDIO."""

from __future__ import annotations

import asyncio
import os
import socket
import stat
import struct
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import Protocol

from websockets.asyncio.server import Server, ServerConnection, unix_serve
from websockets.exceptions import ConnectionClosed

from .errors import CleanupFailedError, RuntimeUnavailableError
from .managed_protocol import MAX_LINE_BYTES, parse_line

EXECUTION_SOCKET_NAME = "execution.sock"


class ExecServerStdio(Protocol):
    async def send_line(self, line: bytes) -> None: ...

    async def receive_line(
        self, maximum_bytes: int, *, on_progress: Callable[[], None]
    ) -> bytes: ...


class CodexExecutorRelay:
    def __init__(
        self,
        directory: Path,
        channel: ExecServerStdio,
        *,
        uid: int,
        gid: int,
        verify_owner: Callable[[], None],
    ) -> None:
        self.path = directory / EXECUTION_SOCKET_NAME
        self._channel = channel
        self._uid = uid
        self._gid = gid
        self._verify_owner = verify_owner
        self._server: Server | None = None
        self._identity: tuple[int, int] | None = None
        self._served = False

    async def start(self) -> None:
        self._verify_owner()
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            listener.bind(str(self.path))
            node = self.path.lstat()
            self._identity = (node.st_dev, node.st_ino)
            os.chown(self.path, 0, self._gid)
            os.chmod(self.path, 0o660)
            self.verify()
            self._server = await unix_serve(
                self._serve,
                sock=listener,
                max_size=MAX_LINE_BYTES - 1,
                compression=None,
                ping_interval=None,
                close_timeout=1,
            )
        except BaseException:
            listener.close()
            self._unlink()
            raise

    def verify(self) -> None:
        self._verify_owner()
        node = self.path.lstat()
        if (
            (node.st_dev, node.st_ino) != self._identity
            or not stat.S_ISSOCK(node.st_mode)
            or node.st_uid != 0
            or node.st_gid != self._gid
            or stat.S_IMODE(node.st_mode) != 0o660
        ):
            raise RuntimeUnavailableError("managed execution socket identity changed")

    async def _serve(self, connection: ServerConnection) -> None:
        peer = connection.transport.get_extra_info("socket")
        try:
            _, uid, gid = struct.unpack(
                "3i",
                peer.getsockopt(
                    socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")
                ),
            )
            self.verify()
        except OSError, RuntimeUnavailableError:
            await connection.close(1008)
            return
        if self._served or (uid, gid) != (self._uid, self._gid):
            await connection.close(1008)
            return
        self._served = True

        async def forward_requests() -> None:
            async for message in connection:
                self.verify()
                if not isinstance(message, str):
                    raise RuntimeUnavailableError(
                        "managed execution message is not text"
                    )
                line = message.encode("utf-8") + b"\n"
                parse_line(line, MAX_LINE_BYTES)
                await self._channel.send_line(line)

        async def forward_replies() -> None:
            while line := await self._channel.receive_line(
                MAX_LINE_BYTES, on_progress=self._verify_owner
            ):
                self.verify()
                parse_line(line, MAX_LINE_BYTES)
                await connection.send(line[:-1].decode("utf-8"))

        tasks = (
            asyncio.create_task(forward_requests()),
            asyncio.create_task(forward_replies()),
        )
        try:
            finished, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in finished:
                task.result()
        except ConnectionClosed:
            pass
        except Exception:
            await connection.close(1011)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    def revoke(self) -> None:
        if self._server is not None:
            self._server.close()

    async def close(self, deadline: float) -> None:
        self.revoke()
        if self._server is not None:
            try:
                async with asyncio.timeout_at(deadline):
                    await self._server.wait_closed()
            except TimeoutError as exc:
                raise CleanupFailedError(
                    "managed execution relay did not drain"
                ) from exc
        self._unlink()

    def _unlink(self) -> None:
        if self._identity is None:
            return
        with suppress(FileNotFoundError):
            node = self.path.lstat()
            if (node.st_dev, node.st_ino) != self._identity:
                raise CleanupFailedError("managed execution socket identity changed")
            self.path.unlink()
