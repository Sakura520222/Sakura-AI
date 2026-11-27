"""Host-verified inventory and exact runtime factory selection."""

from __future__ import annotations

import asyncio
import os
import stat
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated, Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field

from backend.core.config import get_settings
from backend.services.agent_team.sandbox_client import (
    SandboxExecutionConfig,
    SandboxExecutionRunner,
    create_ready_execution_runner,
    sandbox_request,
)
from backend.services.agent_team.workspace_service import AgentTeamWorkspaceService
from backend.services.claude_deployment import AppClaudeEnrollment
from backend.services.claude_sandbox_transport import probe_claude_code
from backend.services.codex_deployment import AppCodexEnrollment
from backend.services.opencode_acp_contract import probe_opencode
from backend.services.opencode_deployment import AppOpenCodeEnrollment
from backend.services.opencode_sandbox_transport import SandboxOpenCodeTransport
from backend.services.runtime_catalog import ArtifactIdentity, Backend, VerifiedArtifact
from sandboxer.src.sakura_ai_sandboxer.claude_enrollment import (
    CLAUDE_SDK_VERSION,
    ClaudeEnrollment,
    load_claude_enrollment,
)
from sandboxer.src.sakura_ai_sandboxer.codex_enrollment import (
    PINNED_RELEASE,
    CodexEnrollment,
    EnrollmentUnavailable,
)
from sandboxer.src.sakura_ai_sandboxer.opencode_enrollment import (
    OPENCODE_VERSION,
    OpenCodeEnrollment,
    load_opencode_enrollment,
)

_Digest = Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]
_ProofHash = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
_Policy = CodexEnrollment | OpenCodeEnrollment | ClaudeEnrollment
_ProfileProtocol = Literal["jsonl", "acp-v1", "claude-agent-sdk"]
_IDENTITIES: dict[Backend, tuple[str, _ProfileProtocol]] = {
    "codex_app_server": (PINNED_RELEASE, "jsonl"),
    "opencode": (OPENCODE_VERSION, "acp-v1"),
    "claude_code": (CLAUDE_SDK_VERSION, "claude-agent-sdk"),
}


class _DaemonArtifact(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    backend: Backend
    version: str
    protocol: _ProfileProtocol
    manifest_digest: _Digest | None
    local_config_digest: _Digest
    enrollment_digest: _ProofHash


class InstalledRuntimeArtifact(BaseModel):
    """Safe diagnostics. Local image IDs never become OCI catalog identities."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    backend: Backend
    version: str
    protocol: _ProfileProtocol
    manifest_digest: _Digest | None
    local_config_digest: _Digest
    can_probe: bool = False
    protocol_verified: bool = False


class SandboxRuntimeHostRegistry:
    def __init__(
        self,
        socket_path: str,
        *,
        codex_enrollment: AppCodexEnrollment | None,
        opencode_enrollment: AppOpenCodeEnrollment | None = None,
        claude_enrollment: AppClaudeEnrollment | None = None,
    ):
        self._client = SandboxExecutionConfig(
            socket_path=socket_path,
            timeout_seconds=5.0,
            cleanup_margin_seconds=5.0,
            request_timeout_seconds=10.0,
            max_output_bytes=4096,
            max_response_bytes=8192,
        )
        self._socket = Path(self._client.socket_path)
        self._codex = (
            codex_enrollment.policy
            if codex_enrollment is not None
            and codex_enrollment.socket_path == self._client.socket_path
            else None
        )
        try:
            self._opencode = load_opencode_enrollment(self._socket.parent)
        except EnrollmentUnavailable:
            self._opencode = None
        self._opencode_factory = (
            opencode_enrollment
            if opencode_enrollment is not None
            and opencode_enrollment.socket_path == self._client.socket_path
            and opencode_enrollment.policy == self._opencode
            else None
        )
        try:
            self._claude = load_claude_enrollment(self._socket.parent)
        except EnrollmentUnavailable:
            self._claude = None
        self._claude_factory = (
            claude_enrollment
            if claude_enrollment is not None
            and claude_enrollment.socket_path == self._client.socket_path
            and claude_enrollment.policy == self._claude
            else None
        )

    def _enrollment(self, backend: Backend) -> _Policy | None:
        if backend == "codex_app_server":
            return self._codex
        if backend == "opencode":
            return self._opencode
        if backend == "claude_code":
            return self._claude
        return None

    def _socket_identity(self, enrollment: _Policy) -> tuple[int, ...]:
        if (
            not enrollment.current()
            or self._socket.parent != enrollment.root
            or (os.geteuid(), os.getegid()) != (enrollment.app_uid, enrollment.app_gid)
        ):
            raise EnrollmentUnavailable("Runtime enrollment does not match the App")
        directory = enrollment.root.lstat()
        metadata = self._socket.lstat()
        if (
            (directory.st_dev, directory.st_ino) != enrollment.identity[:2]
            or not stat.S_ISDIR(directory.st_mode)
            or directory.st_uid != 0
            or directory.st_gid != enrollment.socket_group
            or stat.S_IMODE(directory.st_mode) != 0o750
            or not stat.S_ISSOCK(metadata.st_mode)
            or metadata.st_uid != enrollment.daemon_uid
            or metadata.st_gid != enrollment.socket_group
            or stat.S_IMODE(metadata.st_mode) != 0o660
        ):
            raise EnrollmentUnavailable("Sandboxd socket identity is unavailable")
        return (
            metadata.st_dev,
            metadata.st_ino,
            metadata.st_uid,
            metadata.st_gid,
            metadata.st_mode,
        )

    async def diagnostics(
        self, backend: Backend
    ) -> tuple[InstalledRuntimeArtifact, ...]:
        enrollment = self._enrollment(backend)
        if enrollment is None:
            return ()
        try:
            endpoint = self._socket_identity(enrollment)
            response = await sandbox_request(
                self._client, "GET", f"/v1/runtime-artifacts/{backend}"
            )
            if self._socket_identity(enrollment) != endpoint:
                return ()
            payload = response.get("data")
            if not isinstance(payload, dict) or payload.keys() != {"artifact"}:
                return ()
            proof = _DaemonArtifact.model_validate(payload["artifact"])
        except Exception:
            return ()

        version, protocol = _IDENTITIES[backend]
        _, separator, digest = enrollment.image_digest.partition("@")
        manifest = digest if separator else None
        if (
            proof.backend != backend
            or proof.version != version
            or proof.protocol != protocol
            or proof.enrollment_digest != enrollment.content_digest.hex()
            or proof.manifest_digest != manifest
            or (
                manifest is None
                and proof.local_config_digest != enrollment.image_digest
            )
        ):
            return ()
        return (
            InstalledRuntimeArtifact(
                backend=backend,
                version=version,
                protocol=protocol,
                manifest_digest=manifest,
                local_config_digest=proof.local_config_digest,
                can_probe=backend in {"claude_code", "opencode"},
            ),
        )

    async def list_candidates(self, backend: Backend) -> tuple[ArtifactIdentity, ...]:
        return tuple(
            ArtifactIdentity(
                backend=item.backend,
                version=item.version,
                protocol=item.protocol,
                digest=item.manifest_digest,
            )
            for item in await self.diagnostics(backend)
            if item.manifest_digest is not None
        )

    async def verify(self, identity: ArtifactIdentity) -> VerifiedArtifact | None:
        if identity in await self.list_candidates(identity.backend):
            return VerifiedArtifact(identity, "sandboxd")
        return None

    async def can_route(self, identity: ArtifactIdentity) -> bool:
        if identity.backend == "codex_app_server":
            policy = self._codex
            if policy is None or not policy.workspace_modes:
                return False
            _, separator, manifest = policy.image_digest.partition("@")
            return bool(
                separator
                and identity.digest == manifest
                and (identity.version, identity.protocol) == _IDENTITIES["codex_app_server"]
                and policy.current()
            )
        factory = {
            "claude_code": self._claude_factory,
            "opencode": self._opencode_factory,
        }.get(identity.backend)
        if factory is None:
            return False
        policy = factory.policy
        _, separator, manifest = policy.image_digest.partition("@")
        return bool(
            separator
            and identity.digest == manifest
            and (identity.version, identity.protocol) == _IDENTITIES[identity.backend]
            and policy.admits(
                image_digest=policy.image_digest, model_id=policy.model_id
            )
        )

    async def probe_installed(
        self, backend: Backend, local_config_digest: str
    ) -> InstalledRuntimeArtifact | None:
        """Run an initialization-only probe from a private, empty workspace."""
        before = await self.diagnostics(backend)
        if (
            not before
            or not before[0].can_probe
            or before[0].local_config_digest != local_config_digest
        ):
            return None
        settings = get_settings()
        workspaces = AgentTeamWorkspaceService()
        with TemporaryDirectory(
            prefix="runtime-probe-", dir=workspaces.base_dir
        ) as workspace:
            runner = await create_ready_execution_runner(
                workspace,
                workspaces,
                backend="sandbox",
                deploy_mode=settings.sakura_deploy_mode,
                expected_runtime=settings.agent_team_sandbox_runtime,
                expected_instance_id=settings.agent_team_sandbox_expected_instance_id,
                expected_workspace_root=settings.agent_team_sandbox_expected_workspace_root,
                expected_digest=settings.agent_team_sandbox_runner_image_digest,
            )
            probe = (
                self.probe_claude_protocol
                if backend == "claude_code"
                else self.probe_opencode_protocol
            )
            result = await probe(runner, isolation_id=uuid4(), read_idle_seconds=10.0)
        if (
            result is None
            or result.model_copy(update={"protocol_verified": False}) != before[0]
        ):
            return None
        return result

    async def probe_opencode_protocol(
        self,
        runner: SandboxExecutionRunner,
        *,
        isolation_id: UUID,
        read_idle_seconds: float,
        cancel_event: asyncio.Event | None = None,
    ) -> InstalledRuntimeArtifact | None:
        """Verify ACP in an already admitted workspace. Listings never run probes."""
        enrollment = self._opencode
        if enrollment is None or runner.config.socket_path != self._client.socket_path:
            return None
        before = await self.diagnostics("opencode")
        if not before:
            return None
        transport = SandboxOpenCodeTransport(
            runner,
            isolation_id=isolation_id,
            image_digest=enrollment.image_digest,
        )
        await probe_opencode(
            transport,
            isolation_id=isolation_id,
            read_idle_seconds=read_idle_seconds,
            cancel_event=cancel_event,
        )
        if await self.diagnostics("opencode") != before:
            return None
        return before[0].model_copy(update={"protocol_verified": True})

    async def probe_claude_protocol(
        self,
        runner: SandboxExecutionRunner,
        *,
        isolation_id: UUID,
        read_idle_seconds: float,
        cancel_event: asyncio.Event | None = None,
    ) -> InstalledRuntimeArtifact | None:
        enrollment = self._claude
        if enrollment is None or runner.config.socket_path != self._client.socket_path:
            return None
        before = await self.diagnostics("claude_code")
        if not before:
            return None
        await probe_claude_code(
            runner,
            isolation_id=isolation_id,
            image_digest=enrollment.image_digest,
            read_idle_seconds=read_idle_seconds,
            cancel_event=cancel_event,
        )
        if await self.diagnostics("claude_code") != before:
            return None
        return before[0].model_copy(update={"protocol_verified": True})


def create_runtime_host_registry(
    socket_path: str | None,
    codex_enrollment: AppCodexEnrollment | None,
    opencode_enrollment: AppOpenCodeEnrollment | None = None,
    claude_enrollment: AppClaudeEnrollment | None = None,
) -> SandboxRuntimeHostRegistry | None:
    if socket_path is None:
        return None
    try:
        return SandboxRuntimeHostRegistry(
            socket_path,
            codex_enrollment=codex_enrollment,
            opencode_enrollment=opencode_enrollment,
            claude_enrollment=claude_enrollment,
        )
    except OSError, ValueError:
        return None
