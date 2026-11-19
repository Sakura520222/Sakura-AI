"""App authority for deployment-enrolled OpenCode ACP turns."""

from __future__ import annotations

import os
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

from loguru import logger

from backend.core.ai_protocol.models import ResolvedModel
from backend.services.agent_team.sandbox_client import (
    SandboxExecutionRunner,
    _canonicalize_socket_path,
)
from backend.services.chat_execution_scope import ChatExecutionScope
from backend.services.codex_registration_authority import CodexRegistrationAuthority
from backend.services.opencode_provider_control import OpenCodeProviderControl
from backend.services.runtime_catalog import RuntimePin
from backend.services.service_execution_capacity import ExecutionOwnership
from sandboxer.src.sakura_ai_sandboxer.opencode_enrollment import (
    EnrollmentUnavailable,
    OpenCodeEnrollment,
    load_opencode_enrollment,
)


@dataclass(frozen=True, slots=True)
class AppOpenCodeEnrollment:
    policy: OpenCodeEnrollment
    socket_path: str
    authority: CodexRegistrationAuthority

    def create_control(
        self,
        runner: SandboxExecutionRunner,
        *,
        task_id: int | None = None,
        execution_round: int | None = None,
        owner: ExecutionOwnership,
        candidate: ResolvedModel,
        read_idle: float | None = None,
        chat: ChatExecutionScope | None = None,
        runtime_pin: RuntimePin | None = None,
        session_factory=None,
    ) -> OpenCodeProviderControl:
        image = self.policy.image_digest
        if runner.config.socket_path != self.socket_path or not self.policy.admits(
            image_digest=image, model_id=candidate.model.model_id
        ):
            raise EnrollmentUnavailable("OpenCode control is outside its deployment")
        return OpenCodeProviderControl(
            runner,
            task_id=task_id,
            execution_round=execution_round,
            owner=owner,
            candidate=candidate,
            image_digest=image,
            authority=self.authority,
            chat=chat,
            runtime_pin=runtime_pin,
            read_idle=read_idle,
            session_factory=session_factory,
        )


@asynccontextmanager
async def app_opencode_enrollment(socket_path: str | None):
    deployment = None
    async with AsyncExitStack() as stack:
        if socket_path is not None:
            try:
                path = _canonicalize_socket_path(socket_path)
                policy = load_opencode_enrollment(Path(path).parent)
                if policy is not None and policy.model_id is not None:
                    if (os.geteuid(), os.getegid()) != (policy.app_uid, policy.app_gid):
                        raise EnrollmentUnavailable(
                            "OpenCode App identity does not match"
                        )

                    def admit_scope(scope):
                        return scope.get("backend") == "opencode_acp" and policy.admits(
                            image_digest=scope.get("image_digest"),
                            model_id=scope.get("model_id"),
                        )

                    authority = CodexRegistrationAuthority(admit_scope=admit_scope)
                    await stack.enter_async_context(
                        authority.serve(
                            policy.authority_root,
                            daemon_uid=policy.daemon_uid,
                            daemon_gid=policy.daemon_gid,
                            socket_group=policy.socket_group,
                        )
                    )
                    deployment = AppOpenCodeEnrollment(policy, path, authority)
            except OSError, RuntimeError, ValueError:
                logger.warning("OpenCode deployment enrollment is unavailable")
        yield deployment
