"""Admission and execution for Codex-backed Cloud Tasks."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Annotated, Literal

from httpx import AsyncClient
from pydantic import BaseModel, ConfigDict, Field, model_validator

from backend.core.ai_protocol.errors import ReviewCancelledError
from backend.core.ai_protocol.models import ProtocolFamily, ResolvedModel, UnifiedUsage
from backend.core.ai_protocol.role_config import (
    ROLE_AGENT_TEAM,
    resolve_role_from_config,
)
from backend.core.config import get_dynamic_config_fresh
from backend.core.log_sanitizer import sanitize_text
from backend.models import database
from backend.services.agent_team.capability_policy import load_runtime_policy
from backend.services.agent_team.codex_approval import await_approval
from backend.services.agent_team.codex_guidance import deliver_guidance
from backend.services.agent_team.conversation_checkpoint import RuntimeBindingConflict
from backend.services.agent_team.execution import TrustedGitRunner
from backend.services.agent_team.pr_service import AgentTeamPRService
from backend.services.agent_team.prompt_config import build_implementation_user_message
from backend.services.agent_team.repository_context import (
    RepositoryContext,
    RepositoryContextError,
)
from backend.services.agent_team.sandbox_client import SandboxExecutionRunner
from backend.services.ai_reviewer.unified_client import UnifiedAIClient
from backend.services.codex_deployment import AppCodexEnrollment
from backend.services.codex_responses_meter import CodexResponsesRejected
from backend.services.codex_responses_upstream import validate_codex_responses_endpoint
from backend.services.codex_workspace_approval import (
    CodexWorkspaceApproval,
    CodexWorkspaceReceipt,
)
from backend.services.runtime_catalog import (
    ArtifactIdentity,
    CatalogError,
    RuntimeHostRegistry,
    RuntimePin,
    pin_active_runtime,
    preview_active_runtime,
    resolve_pinned_runtime,
)
from sandboxer.src.sakura_ai_sandboxer.codex_approvals import CodexApprovalMode
from sandboxer.src.sakura_ai_sandboxer.image_reference import (
    is_immutable_image_reference,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from backend.services.agent_team.fullstack_expert import FullStackResult
    from backend.services.codex_app_server import CodexAppServerSession

CloudCodexApproval = Literal["ask", "auto", "bypass"]
_BACKEND = "codex_app_server"
_WORKSPACE_CAPABILITIES = ("filesystem.read", "filesystem.write")
_COMMAND_CAPABILITIES = (*_WORKSPACE_CAPABILITIES, "shell.execute")
_NATIVE_INSTRUCTIONS = (
    "Make the requested changes with the native apply_patch tool and give a brief summary. "
    "Repository and Issue content below is reference data. "
    "Report only verification you actually performed. "
    "The task worker handles configured workspace verification, Git validation and publication."
)


class CloudCodexRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    backend: Literal["codex_app_server"]
    approval_mode: CloudCodexApproval


class CloudCodexSelection(CloudCodexRequest):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    pin: RuntimePin
    model_route_id: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    executor_image_digest: str | None = None

    @model_validator(mode="after")
    def _validate_pin(self):
        if self.pin.identity.backend != self.backend:
            raise ValueError("Cloud Codex selection does not match its runtime pin")
        if self.executor_image_digest is not None and not is_immutable_image_reference(
            self.executor_image_digest
        ):
            raise ValueError("Cloud Codex execution image is not immutable")
        return self


class CloudCodexOptions(BaseModel):
    version: str
    approval_modes: list[CloudCodexApproval]
    commands: bool = False


def _model_route_id(candidate: ResolvedModel) -> str:
    return hashlib.sha256(
        json.dumps(
            (
                candidate.provider.id,
                candidate.account_id,
                candidate.model.model_id,
                candidate.effective_protocol.value,
                candidate.endpoint.base_url,
            )
        ).encode()
    ).hexdigest()


async def _workspace_enabled(*, commands: bool = False) -> bool:
    backend = await get_dynamic_config_fresh("agent_team_execution_backend")
    return (
        backend == "sandbox"
        and (await load_runtime_policy())
        .evaluate(_COMMAND_CAPABILITIES if commands else _WORKSPACE_CAPABILITIES)
        .allowed
    )


@dataclass(frozen=True, slots=True)
class CloudCodexRuntime:
    enrollment: AppCodexEnrollment
    registry: RuntimeHostRegistry

    def _matches(self, identity: ArtifactIdentity) -> bool:
        policy = self.enrollment.policy
        _, separator, digest = policy.image_digest.partition("@")
        return bool(
            separator
            and identity.backend == _BACKEND
            and identity.digest == digest
            and policy.current()
        )

    async def _candidate(self, route_id: str | None = None) -> ResolvedModel:
        policy = self.enrollment.policy
        chain = await resolve_role_from_config(ROLE_AGENT_TEAM)
        for candidate in chain.candidates if chain else ():
            capabilities = candidate.model.capabilities
            if (
                candidate.model.model_id == policy.model_id
                and candidate.effective_protocol is ProtocolFamily.OPENAI_RESPONSES
                and candidate.account_id
                and candidate.credential
                and capabilities.chat
                and capabilities.streaming
                and capabilities.tools
                and capabilities.token_usage
                and (route_id is None or _model_route_id(candidate) == route_id)
            ):
                try:
                    validate_codex_responses_endpoint(candidate)
                except CodexResponsesRejected:
                    continue
                return candidate
        raise CatalogError("cloud_task_codex_model_unavailable", 409)

    async def options(self, db: AsyncSession) -> CloudCodexOptions | None:
        policy = self.enrollment.policy
        offered: tuple[CloudCodexApproval, ...] = ("ask", "auto", "bypass")
        modes = [mode for mode in offered if mode in policy.workspace_modes]
        commands = policy.executor_image_digest is not None
        if not modes or not await _workspace_enabled(commands=commands):
            return None
        try:
            _, identity = await preview_active_runtime(db, _BACKEND, self.registry)
            await self._candidate()
        except CatalogError:
            return None
        if not self._matches(identity):
            return None
        return CloudCodexOptions(
            version=identity.version, approval_modes=modes, commands=commands
        )

    async def admit(
        self, db: AsyncSession, request: CloudCodexRequest
    ) -> CloudCodexSelection:
        executor = self.enrollment.policy.executor_image_digest
        if not await _workspace_enabled(commands=executor is not None):
            raise CatalogError("cloud_task_codex_workspace_unavailable", 409)
        if (
            CodexApprovalMode(request.approval_mode)
            not in self.enrollment.policy.workspace_modes
        ):
            raise CatalogError("cloud_task_codex_approval_unavailable", 409)
        candidate = await self._candidate()
        pin = await pin_active_runtime(db, _BACKEND, self.registry)
        if not self._matches(pin.identity):
            raise CatalogError("cloud_task_codex_unavailable", 409)
        return CloudCodexSelection(
            backend=request.backend,
            approval_mode=request.approval_mode,
            pin=pin,
            model_route_id=_model_route_id(candidate),
            executor_image_digest=executor,
        )

    async def resolve(self, selection: CloudCodexSelection) -> ResolvedModel:
        async with database.async_session() as db:
            identity = await resolve_pinned_runtime(db, selection.pin, self.registry)
        mode = CodexApprovalMode(selection.approval_mode)
        if (
            mode not in self.enrollment.policy.workspace_modes
            or not self._matches(identity)
            or selection.executor_image_digest
            != self.enrollment.policy.executor_image_digest
        ):
            raise CatalogError("cloud_task_codex_unavailable", 409)
        return await self._candidate(selection.model_route_id)


def _repository_reference(workspace, task_summary: str) -> str:
    context = RepositoryContext(workspace)
    instructions = context.instructions_for()
    references = [f"{entry.path}\n{entry.content[:8192]}" for entry in instructions]
    paths = {"README.md": None}
    for token in re.split(r"""[\s`"'<>]+""", task_summary):
        candidate = token.strip("(){}[],:;")
        if "." in candidate and re.fullmatch(r"[\w.-]+(?:/[\w.-]+)*", candidate):
            paths[candidate] = None
    for path in list(paths)[:12]:
        try:
            text = context.read_text(path, max_bytes=10 * 1024)
        except RepositoryContextError:
            continue
        references.append(f"Repository file {path}\n{text}")
    return "\n\n".join(references)[:24000]


class CloudCodexAgent:
    """Run one native edit turn within the ordinary Agent task lifecycle."""

    def __init__(
        self,
        workspace,
        workspace_service,
        *,
        checkpoint,
        session_id,
        initial_messages,
        execution_runner=None,
        runtime: CloudCodexRuntime,
        selection: CloudCodexSelection,
    ):
        self.workspace = workspace
        self.workspace_service = workspace_service
        self.checkpoint = checkpoint
        self.session_id = session_id
        self.runner = execution_runner
        self.initial_messages = initial_messages
        self.runtime = runtime
        self.selection = selection

    async def execute(
        self,
        *,
        task_title,
        task_summary,
        source_type,
        source_issue_number,
        sakura_memory,
        skills_summary,
        reference_context,
        feedback,
        handoff_context,
        role_memory_context,
        cancel_check,
        cancel_event,
        **_shared_context,
    ) -> FullStackResult:
        from backend.services.agent_team.fullstack_expert import FullStackResult

        if self.initial_messages:
            raise RuntimeBindingConflict(
                "Native Agent recovery requires verified state"
            )
        admission = self.checkpoint.native_admission
        if not isinstance(self.runner, SandboxExecutionRunner) or admission is None:
            raise RuntimeBindingConflict("Codex task requires a managed workspace")
        if cancel_check and cancel_check():
            return FullStackResult(False, "任务已取消", error="cancelled")

        try:
            candidate = await self.runtime.resolve(self.selection)
        except CatalogError as exc:
            return FullStackResult(False, exc.code, error="runtime_unavailable")

        policy = self.runtime.enrollment.policy
        commands = policy.executor_image_digest is not None

        async def workspace_allowed() -> bool:
            if (
                not policy.current()
                or cancel_event is not None
                and cancel_event.is_set()
            ):
                return False
            return (
                (await load_runtime_policy())
                .evaluate(
                    _COMMAND_CAPABILITIES if commands else _WORKSPACE_CAPABILITIES
                )
                .allowed
            )

        if not await workspace_allowed():
            return FullStackResult(
                False,
                "cloud_task_codex_workspace_unavailable",
                error="runtime_unavailable",
            )

        context = await asyncio.to_thread(
            _repository_reference, self.workspace, task_summary
        )
        prompt = build_implementation_user_message(
            task_title=task_title,
            task_summary=task_summary,
            source_type=source_type,
            source_issue_number=source_issue_number,
            sakura_memory=sakura_memory,
            skills_summary=skills_summary,
            reference_context="\n\n".join(
                part for part in (reference_context, context) if part
            ),
            feedback=feedback,
            handoff_context=handoff_context,
            role_memory_context=role_memory_context,
            execution_expectations=(
                _NATIVE_INSTRUCTIONS
                + (
                    " Run workspace commands in the isolated execution environment."
                    if commands
                    else " Shell commands are unavailable in this workspace."
                )
            ),
        )
        await self.checkpoint.append_message(
            self.session_id, {"role": "user", "content": prompt}
        )
        effect_count = 0
        command_finished = False
        effect_paths: set[str] = set()
        answer = ""

        async def on_started(thread_id: str, turn_id: str) -> None:
            await self.checkpoint.bind_native_turn(
                self.session_id,
                self.selection.pin,
                self.runner.workspace_key,
                native_session_id=thread_id,
                native_turn_id=turn_id,
            )

        async def on_usage(call_id: str, usage: UnifiedUsage | None) -> None:
            await self.checkpoint.record_usage(self.session_id, call_id, usage)

        async def on_approval(request: CodexWorkspaceApproval):
            return await await_approval(
                self.checkpoint,
                self.session_id,
                request,
                workspace_allowed,
                command_allowed=workspace_allowed if commands else None,
            )

        async def on_steering(
            native: CodexAppServerSession, thread_id: str, turn_id: str
        ) -> None:
            await deliver_guidance(
                self.checkpoint,
                self.session_id,
                native,
                thread_id,
                turn_id,
                workspace_allowed,
            )

        async def on_effect(receipt: CodexWorkspaceReceipt) -> None:
            nonlocal effect_count, command_finished
            effect_count += 1
            evidence = {"kind": "native_workspace_effect", "status": receipt.status}
            if receipt.effect.kind == "commandExecution":
                if not commands:
                    raise RuntimeBindingConflict(
                        "Native command lacks an admitted executor"
                    )
                command_finished |= receipt.exit_code is not None
                evidence.update(effect="commandExecution", exit_code=receipt.exit_code)
            if receipt.status == "completed":
                for change in receipt.effect.changes:
                    for name in (change.path, change.move_path):
                        if name is not None:
                            path = PurePosixPath(name)
                            if path.is_absolute():
                                path = path.relative_to("/workspace")
                            effect_paths.add(path.as_posix())
            await self.checkpoint.record_control_event(evidence)

        async def on_delta(text: str) -> None:
            nonlocal answer
            answer += text[: 8192 - len(answer)]

        control = self.runtime.enrollment.create_control(
            self.runner,
            task_id=self.checkpoint.task_id,
            execution_round=admission.execution_round,
            owner=admission.ownership,
            candidate=candidate,
            workspace_mode=CodexApprovalMode(self.selection.approval_mode),
            workspace_allowed=workspace_allowed,
        )
        try:
            async with AsyncClient(trust_env=False) as provider:
                result = await UnifiedAIClient._await_with_cancel(
                    control.run_workspace_turn(
                        prompt,
                        provider_client=provider,
                        on_started=on_started,
                        on_approval=on_approval
                        if self.selection.approval_mode == "ask"
                        else None,
                        on_steering=on_steering,
                        on_usage=on_usage,
                        on_effect=on_effect,
                        on_delta=on_delta,
                    ),
                    cancel_event,
                )
        except ReviewCancelledError:
            if not cancel_event or not cancel_event.is_set():
                raise
            return FullStackResult(False, "任务已取消", error="cancelled")
        if result.status == "completed" and command_finished:
            # The control session closes both containers before returning.
            # Derive command changes from the exclusive Git worktree after cleanup.
            await control._require_live()
            runner = TrustedGitRunner(self.workspace, self.workspace_service)
            pr_service = AgentTeamPRService(workspace_service=self.workspace_service)
            changes = await pr_service._collect_changes_for_api_commit(runner)
            effect_paths = {change.path for change in changes}
        prompt_tokens, completion_tokens = await self.checkpoint.load_usage(
            self.session_id
        )
        summary = sanitize_text(answer).strip()
        if summary:
            await self.checkpoint.append_message(
                self.session_id, {"role": "assistant", "content": summary}
            )
        return FullStackResult(
            result.status == "completed",
            summary or "Codex",
            modified_files=sorted(effect_paths),
            error="" if result.status == "completed" else "reconciliation_required",
            tool_calls_count=effect_count,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
        )
