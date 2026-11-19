"""One initialization exchange over an admitted sandboxd workspace lease."""

from __future__ import annotations

import asyncio
import json
import re
from typing import Literal
from uuid import UUID, uuid4

from backend.core.log_sanitizer import sensitive_log_scope
from backend.services.agent_team.sandbox_client import (
    SandboxExecutionRunner,
    SandboxProtocolError,
)

InitializationBackend = Literal["opencode_acp", "claude_code_init"]
_BASE = "/v1/runtime-sessions"
_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
IMMUTABLE_IMAGE = re.compile(r"(?:[a-z0-9_.:/-]+@)?sha256:[0-9a-f]{64}")
_MAX_LINE_BYTES = 64 * 1024


class SandboxInitializationConnection:
    def __init__(
        self,
        runner: SandboxExecutionRunner,
        *,
        backend: InitializationBackend,
        isolation_id: UUID,
        image_digest: str,
    ):
        if (
            backend not in ("opencode_acp", "claude_code_init")
            or not isinstance(isolation_id, UUID)
            or not isinstance(image_digest, str)
            or not IMMUTABLE_IMAGE.fullmatch(image_digest)
        ):
            raise ValueError(
                "Managed initialization requires a scoped workspace and immutable image"
            )
        self._runner = runner
        self._backend = backend
        self._isolation_id = isolation_id
        self._image_digest = image_digest
        self._request_id = f"{backend}-{uuid4().hex}"
        self._init_task: asyncio.Task | None = None
        self._token: str | None = None
        self._max_line_bytes = 0
        self._sent = False
        self._read = False
        self._closed = False

    @property
    def isolation_id(self) -> UUID:
        return self._isolation_id

    async def _open(self) -> None:
        await self._runner.ensure_ready(expected_runtime="docker", require_digest=True)
        payload = await self._runner._request(
            "POST",
            _BASE,
            {
                "backend": self._backend,
                "request_id": self._request_id,
                "workspace_key": self._runner.workspace_key,
            },
        )
        data = self._data(payload)
        token = data.get("session_token")
        if (
            data.get("request_id") != self._request_id
            or not isinstance(token, str)
            or not _TOKEN.fullmatch(token)
        ):
            raise SandboxProtocolError(
                "managed_initialization_managed_admission_invalid"
            )
        # Retain the admitted cleanup token even if the profile evidence fails.
        self._token = token
        maximum = data.get("max_line_bytes")
        if (
            data.get("backend") != self._backend
            or data.get("image_digest") != self._image_digest
            or type(maximum) is not int
            or not 0 < maximum <= _MAX_LINE_BYTES
        ):
            raise SandboxProtocolError(
                "managed_initialization_managed_admission_invalid"
            )
        self._max_line_bytes = maximum

    @staticmethod
    def _data(payload: dict) -> dict:
        data = payload.get("data")
        if not isinstance(data, dict):
            raise SandboxProtocolError("managed_initialization_managed_frame_invalid")
        return data

    async def _request(
        self, method: str, path: str, *, line: bytes | None = None
    ) -> dict:
        token = self._token
        if token is None:
            raise SandboxProtocolError(
                "managed_initialization_managed_session_unavailable"
            )
        with sensitive_log_scope(token):
            payload = await self._runner._request(
                method,
                f"{_BASE}/{self._request_id}/{path}",
                managed_session_token=token,
                raw_body=line,
            )
        return self._data(payload)

    async def send(self, frame: dict) -> None:
        if self._closed or self._init_task is not None:
            raise SandboxProtocolError("managed_initialization_probe_scope_required")
        # Cancellation can interrupt the sender without discarding an admitted
        # token. aclose joins the opening task before requesting daemon cleanup.
        self._init_task = asyncio.create_task(self._open())
        await asyncio.shield(self._init_task)
        line = json.dumps(frame, ensure_ascii=False, allow_nan=False).encode() + b"\n"
        if len(line) > self._max_line_bytes:
            raise SandboxProtocolError("managed_initialization_managed_frame_invalid")
        acknowledgement = await self._request("POST", "stdin/0", line=line)
        if (
            type(acknowledgement.get("sequence")) is not int
            or acknowledgement != {"sequence": 0, "delivered": True}
            or acknowledgement["delivered"] is not True
        ):
            raise SandboxProtocolError("managed_initialization_managed_frame_invalid")
        self._sent = True

    async def receive(self) -> dict | None:
        if not self._sent or self._read or self._closed:
            return None
        while True:
            data = await self._request("GET", "stdout/0")
            if type(data.get("sequence")) is not int or data["sequence"] != 0:
                raise SandboxProtocolError(
                    "managed_initialization_managed_frame_invalid"
                )
            if data == {"sequence": 0, "state": "pending"}:
                continue
            self._read = True
            if data == {"sequence": 0, "state": "closed"}:
                return None
            line = data.get("line")
            if (
                data.keys() != {"sequence", "state", "line"}
                or data["state"] != "ready"
                or not isinstance(line, str)
                or len(line.encode()) > self._max_line_bytes
                or not line.endswith("\n")
                or "\n" in line[:-1]
            ):
                raise SandboxProtocolError(
                    "managed_initialization_managed_frame_invalid"
                )
            frame = json.loads(line)
            if not isinstance(frame, dict):
                raise SandboxProtocolError(
                    "managed_initialization_managed_frame_invalid"
                )
            return frame

    async def aclose(self) -> None:
        if self._closed:
            return
        if self._init_task is not None:
            await asyncio.gather(self._init_task, return_exceptions=True)
        if self._token is not None:
            result = await self._request("POST", "cancel")
            if result != {"closed": True} or result["closed"] is not True:
                raise SandboxProtocolError(
                    "managed_initialization_managed_cleanup_unverified"
                )
            self._token = None
        self._closed = True
