"""App-side lifecycle for deployment-enrolled Codex sessions."""

from __future__ import annotations

import os
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

from loguru import logger

from backend.services.agent_team.sandbox_client import _canonicalize_socket_path
from backend.services.codex_registration_authority import CodexRegistrationAuthority
from sandboxer.src.sakura_ai_sandboxer.codex_approvals import CodexApprovalMode
from sandboxer.src.sakura_ai_sandboxer.codex_enrollment import (
    CodexEnrollment,
    EnrollmentUnavailable,
    load_codex_enrollment,
)


@dataclass(frozen=True, slots=True)
class AppCodexEnrollment:
    policy: CodexEnrollment
    socket_path: str
    authority: CodexRegistrationAuthority

    def create_control(
        self,
        runner,
        *,
        task_id=None,
        execution_round=None,
        owner,
        candidate,
        chat=None,
        read_idle=None,
        session_factory=None,
        read_tool=None,
        workspace_mode: CodexApprovalMode | None = None,
        workspace_allowed=None,
    ):
        from backend.services.codex_provider_control import CodexProviderControl

        # Chat uses the ordinary sandbox client to reach the daemon. The
        # separate native image comes from the protected Codex enrollment.
        image = (
            self.policy.image_digest
            if chat is not None or workspace_mode is not None
            else runner.config.expected_runner_image_digest
        )
        if runner.config.socket_path != self.socket_path or not self.policy.admits(
            image_digest=image,
            model_id=candidate.model.model_id,
            read_tool_requested=read_tool is not None,
            chat_requested=chat is not None,
            workspace_mode=workspace_mode,
        ):
            raise EnrollmentUnavailable(
                "Codex control is outside the deployment enrollment"
            )
        return CodexProviderControl(
            runner,
            task_id=task_id,
            execution_round=execution_round,
            owner=owner,
            candidate=candidate,
            chat=chat,
            read_idle=read_idle,
            session_factory=session_factory,
            authority=self.authority,
            read_tool=read_tool,
            approved_image_digest=image,
            workspace_mode=workspace_mode,
            workspace_allowed=workspace_allowed,
            isolated_executor=workspace_mode is not None
            and self.policy.executor_image_digest is not None,
        )


@asynccontextmanager
async def app_codex_enrollment(socket_path: str | None):
    """Own the private authority socket and expose its enrollment to trusted callers."""
    deployment = None
    async with AsyncExitStack() as stack:
        if socket_path is not None:
            try:
                path = _canonicalize_socket_path(socket_path)
                policy = load_codex_enrollment(Path(path).parent)
                if policy is not None:
                    if (os.geteuid(), os.getegid()) != (policy.app_uid, policy.app_gid):
                        raise EnrollmentUnavailable(
                            "Codex App process identity does not match"
                        )

                    def admit_scope(scope):
                        return policy.admits(
                            image_digest=scope.get("image_digest"),
                            model_id=scope.get("model_id"),
                            read_tool_requested=scope.get("read_tool") is not None,
                            chat_requested=scope.get("chat") is not None,
                            workspace_mode=scope.get("workspace_mode"),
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
                    deployment = AppCodexEnrollment(policy, path, authority)
            except OSError, RuntimeError, ValueError:
                logger.warning("Codex deployment enrollment is unavailable")
        yield deployment
