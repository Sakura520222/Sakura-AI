"""OpenCode ACP initialization over an admitted sandboxd workspace lease."""

from __future__ import annotations

from uuid import UUID

from backend.services.agent_team.sandbox_client import SandboxExecutionRunner
from backend.services.opencode_acp_contract import OpenCodeError, OpenCodeLaunch
from backend.services.sandbox_initialization import (
    IMMUTABLE_IMAGE,
    SandboxInitializationConnection,
)


class SandboxOpenCodeTransport:
    """Create a handshake-only channel for a trusted, workspace-scoped runner."""

    def __init__(
        self, runner: SandboxExecutionRunner, *, isolation_id: UUID, image_digest: str
    ):
        if (
            not isinstance(isolation_id, UUID)
            or not isinstance(image_digest, str)
            or not IMMUTABLE_IMAGE.fullmatch(image_digest)
        ):
            raise ValueError(
                "OpenCode requires an isolated workspace and immutable image"
            )
        self._runner = runner
        self._isolation_id = isolation_id
        self._image_digest = image_digest

    def open(self, launch: OpenCodeLaunch) -> SandboxInitializationConnection:
        if launch.isolation_id != self._isolation_id or launch.model is not None:
            raise OpenCodeError("opencode_probe_scope_required")
        return SandboxInitializationConnection(
            self._runner,
            backend="opencode_acp",
            isolation_id=self._isolation_id,
            image_digest=self._image_digest,
        )
