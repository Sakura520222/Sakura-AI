"""Agent Worker - Agent 状态机

状态流转：
  queued → cloning → editing → validating → pushing → pr_opened → completed
                                                                                         ↗
                                               iterating ─────────────────────────────────┘
  任何阶段失败 → failed
  任何阶段取消 → cancelled
"""

from __future__ import annotations

import asyncio
import json
import re
from datetime import UTC, datetime
from functools import partial, wraps
from pathlib import Path

from loguru import logger

from backend.core.config import get_dynamic_config_fresh, get_settings
from backend.core.log_context import task_logging
from backend.core.log_sanitizer import sanitize_exception_text, sanitize_text
from backend.models import database as db_module
from backend.models.agent_team_models import (
    AgentTeamFeedback,
    AgentTeamFeedbackSource,
    AgentTeamIteration,
    AgentTeamPatchFile,
    AgentTeamSourceType,
    AgentTeamTask,
    AgentTeamTaskStatus,
    AgentTeamUserPrompt,
)
from backend.models.database import utc_now as _utc_now
from backend.services.agent_team.billing_admission import (
    current_cloud_delivery_generation,
)
from backend.services.agent_team.codex_cloud import (
    CloudCodexAgent,
    CloudCodexRuntime,
    CloudCodexSelection,
)
from backend.services.agent_team.conversation_checkpoint import (
    ConversationCheckpointService,
    NativeExecutionAdmission,
    RuntimeBindingConflict,
)
from backend.services.agent_team.execution import (
    ExecutionRunner,
    LocalExecutionRunner,
)
from backend.services.agent_team.fullstack_expert import FullStackResult
from backend.services.agent_team.git_workspace_service import (
    AgentTeamGitWorkspaceService,
    StalePRHeadError,
)
from backend.services.agent_team.iteration_loop import (
    IterationLoopService,
    IterationOutcome,
)
from backend.services.agent_team.lifecycle_hooks import HookFailure
from backend.services.agent_team.pr_service import AgentTeamPRService
from backend.services.agent_team.sandbox_client import create_ready_execution_runner
from backend.services.agent_team.submission_context import (
    build_agent_task_summary,
    load_agent_task_reference_context,
    load_sakura_memory,
    load_skills_context,
)
from backend.services.agent_team.tools.base import ToolContext
from backend.services.billing_context import billable_record, get_billing_context
from backend.services.service_execution_capacity import (
    current_service_execution_ownership,
    service_execution_scope,
)


def _agent_execution_capacity(function):
    """Gate every Agent entry before workspace setup, keeping cancellation live."""

    @wraps(function)
    async def wrapped(self, task_id: int, *args, **kwargs):
        cancel_event = _cancel_events.setdefault(task_id, asyncio.Event())
        admitted = False
        try:
            async with service_execution_scope("agent", cancel_event=cancel_event):
                admitted = True
                return await function(self, task_id, *args, **kwargs)
        except asyncio.CancelledError:
            await self._update_task(
                task_id,
                status=AgentTeamTaskStatus.CANCELLED.value,
                current_phase="cancelled",
                error_message="Agent execution cancelled",
            )
            await self._expire_pending_prompts_if_terminal(task_id)
            current_task = asyncio.current_task()
            if (
                not admitted
                and cancel_event.is_set()
                and (current_task is None or current_task.cancelling() == 0)
            ):
                # Cooperative queued cancellation follows the worker's normal
                # return contract; runtime cancellation must still propagate.
                return task_id
            raise
        except Exception as exc:
            # Database admission/lease failure must stop work and remain visible
            # to the caller and the outer billing lifetime.
            await self._update_task(
                task_id,
                status=AgentTeamTaskStatus.FAILED.value,
                current_phase="error",
                failed_phase="error",
                error_message=f"{type(exc).__name__}: {exc}",
            )
            await self._expire_pending_prompts_if_terminal(task_id)
            raise
        finally:
            if _cancel_events.get(task_id) is cancel_event:
                _cancel_events.pop(task_id, None)

    return wrapped


def _format_failure_reason(reason: str, modified_files: list[str]) -> str:
    # A guidance admission failure is deliberately retryable even when the
    # Agent has not modified a file. Preserve the marker so the worker can
    # keep pending guidance queued for the next attempt.
    if "guidance_admission_failed" in reason:
        return reason
    if modified_files:
        return reason
    return "Agent 未能生成有效的代码修改"


def _runtime_failure_fields(outcome) -> dict[str, str]:
    """Project precise Harness outcomes onto the compatible task status API.

    A blocked session uses the existing failed-task resume/retry workflow.
    Keep its reason even when no file was changed; otherwise no-progress and
    interrupted-mutation failures become indistinguishable from an empty diff.
    """
    state = getattr(outcome, "outcome", "unrecoverable_error")
    statuses = {
        "blocked": AgentTeamTaskStatus.FAILED.value,
        "cancelled": AgentTeamTaskStatus.CANCELLED.value,
        "unrecoverable_error": AgentTeamTaskStatus.FAILED.value,
    }
    if state not in statuses:
        state = (
            "blocked"
            if getattr(getattr(outcome, "fullstack_result", None), "success", False)
            else "unrecoverable_error"
        )
    return {
        "status": statuses[state],
        "current_phase": state,
        "failed_phase": state,
        "error_message": outcome.reason or state,
    }


def _native_checkpoint(
    task: AgentTeamTask,
    workspace_path: str,
    *,
    fresh: bool = False,
    cloning: bool = False,
) -> ConversationCheckpointService:
    ownership = current_service_execution_ownership("agent")
    if ownership is None:
        if get_billing_context() is not None:
            raise RuntimeBindingConflict("Agent worker ownership is unavailable")
        return ConversationCheckpointService(task.id)
    execution_round = task.execution_round or 0
    if not execution_round and cloning and task.status in {"queued", "candidate"}:
        # The existing task admission hook allocates a first round when an
        # unfinished pre-upgrade task transitions from queued to cloning.
        execution_round = 1
    return ConversationCheckpointService(
        task.id,
        native_admission=NativeExecutionAdmission(
            execution_round,
            task.resume_count or 0,
            workspace_path,
            fresh,
            ownership,
        ),
    )


_DIRECT_PR_NOOP_MESSAGE = (
    "Agent 未产生新的 Git 提交，请通过 Agent Team follow-up 补充要求；"
    "如需重新执行 /agent，请先取消当前任务"
)


def _is_original_pr_task(task: AgentTeamTask) -> bool:
    """Return whether a task targets the original PR head branch.

    Older PR_REVIEW tasks were already created with a ``sakura-agent`` branch
    and do not have the new head identity columns.  Keeping this discriminator
    makes their resume/follow-up path backward compatible while all newly
    created PR tasks use the original branch directly.
    """

    source_type = getattr(task, "source_type", None)
    source_type = getattr(source_type, "value", source_type)
    return source_type == AgentTeamSourceType.PR_REVIEW.value and bool(
        getattr(task, "pr_head_branch", None)
    )


def _get_original_pr_target(
    task: AgentTeamTask,
) -> tuple[str, str, str, str]:
    """Resolve the repository, branch and immutable SHA for a PR task."""

    head_repo_full_name = getattr(task, "pr_head_repo_full_name", None)
    if not head_repo_full_name:
        head_repo_full_name = task.repo_full_name
    parts = str(head_repo_full_name).split("/", 1)
    if len(parts) != 2 or not all(parts):
        raise RuntimeError("PR head 仓库格式无效，无法准备原分支工作区")

    head_branch = getattr(task, "pr_head_branch", None)
    head_sha = getattr(task, "pr_head_sha", None)
    if not head_branch or not head_sha:
        raise RuntimeError("PR head branch/SHA 缺失，无法直接修改原 PR")
    return parts[0], parts[1], str(head_branch), str(head_sha)


def _build_github_pr_url(repo_full_name: str, pr_number: int | None) -> str | None:
    if not repo_full_name or not pr_number:
        return None
    return f"https://github.com/{repo_full_name}/pull/{pr_number}"


class AgentTeamWorker:
    """Agent 专家团队任务处理器 - 完整状态机。"""

    cloud_codex_runtime: CloudCodexRuntime | None = None

    async def _create_agent_execution_runner(
        self,
        workspace: Path,
        workspace_service,
    ) -> ExecutionRunner:
        """Admit one workspace-scoped runner before any Agent code runs."""

        # Backend selection is an admission/security decision.  Do not use
        # the process-local Settings snapshot here: another Web worker may
        # have just switched the deployment from local to sandbox.  The fresh
        # helper reads AppConfig directly and raises on an active DB failure,
        # so an old worker cannot silently continue with a stale local value.
        try:
            backend_value = await get_dynamic_config_fresh(
                "agent_team_execution_backend"
            )
        except Exception as exc:
            raise RuntimeError(
                "Agent execution backend configuration is unavailable; refusing runner admission"
            ) from exc
        if not isinstance(backend_value, str) or not backend_value.strip():
            raise RuntimeError(
                "Agent execution backend configuration is missing; refusing runner admission"
            )

        settings = get_settings()
        return await create_ready_execution_runner(
            str(workspace),
            workspace_service,
            backend=backend_value,
            deploy_mode=getattr(settings, "sakura_deploy_mode", "unknown"),
            expected_runtime=getattr(settings, "agent_team_sandbox_runtime", None),
            expected_instance_id=getattr(
                settings,
                "agent_team_sandbox_expected_instance_id",
                None,
            ),
            expected_workspace_root=getattr(
                settings,
                "agent_team_sandbox_expected_workspace_root",
                None,
            ),
            expected_digest=getattr(
                settings,
                "agent_team_sandbox_runner_image_digest",
                None,
            ),
        )

    async def _check_control_capability(self, task_id, action, required) -> bool:
        from backend.services.agent_team.capability_policy import (
            CapabilitySession,
            load_runtime_policy,
        )

        checkpoint = (
            ConversationCheckpointService(task_id) if task_id is not None else None
        )
        session = CapabilitySession(
            load_runtime_policy,
            task_id=task_id,
            audit=checkpoint.record_control_event if checkpoint else None,
        )
        try:
            return (await session.check(action, required, read_only=False)).allowed
        finally:
            await session.close()

    async def _require_control_capability(self, task_id, action, required) -> None:
        from backend.services.agent_team.capability_policy import CapabilityDenied

        if not await self._check_control_capability(task_id, action, required):
            raise CapabilityDenied("worker_capability_denied")

    async def _admit_workspace_runner(
        self,
        git_service: AgentTeamGitWorkspaceService,
        workspace: Path,
        *,
        cancel_event: asyncio.Event | None = None,
        task_id: int | None = None,
    ) -> ExecutionRunner:
        """Create runner then install untrusted dependencies through it.

        Every production-shaped workspace service must expose both the backend
        preparation and installer hooks.  Preparation is unconditional: even
        when dependency auto-install is disabled (or no dependency manifest
        exists), sandboxd must not be asked to scan a worktree containing an
        inactive host venv.  The backend is derived from the runner instance
        that actually passed admission; the dynamic setting is not reread,
        avoiding a configuration race between runner creation and preparation.
        """

        prepare_workspace = getattr(
            git_service,
            "prepare_workspace_for_execution_backend",
            None,
        )
        if not callable(prepare_workspace):
            raise RuntimeError(
                "Agent workspace service lacks backend preparation contract"
            )
        install_dependencies = git_service.install_workspace_dependencies
        runner = await self._create_agent_execution_runner(
            workspace,
            git_service.workspace_service,
        )
        backend = "local" if isinstance(runner, LocalExecutionRunner) else "sandbox"
        await prepare_workspace(workspace, backend)
        if not await self._check_control_capability(
            task_id, "dependency", ("dependency.install", "filesystem.write")
        ):
            from backend.services.agent_team.dependency_bootstrap import (
                DependencySetupReport,
            )

            git_service.dependency_setup_report = DependencySetupReport(
                "policy_denied", "", ()
            )
            return runner
        if cancel_event is None:
            await install_dependencies(workspace, runner)
        else:
            await install_dependencies(
                workspace,
                runner,
                cancel_event=cancel_event,
            )
        return runner

    @task_logging("agent")
    @billable_record("agent")
    @_agent_execution_capacity
    async def process_task(self, task_id: int, resume: bool = False) -> int:
        """处理 Agent 专家团队任务，完整执行闭环。"""
        # 注册取消信号
        cancel_event = _cancel_events.get(task_id)
        if cancel_event is None:
            cancel_event = asyncio.Event()
            _cancel_events[task_id] = cancel_event

        control_watch = None
        cloud_publishing = False
        is_cloud = False
        ci_rule = None
        try:
            task = await self._load_task(task_id)
            is_cloud = task.source_type == AgentTeamSourceType.CLOUD.value
            cloud_reference = None
            native_agent_factory = None
            native_validation = None
            if is_cloud:
                from backend.services.agent_team.cloud_tasks import (
                    require_cloud_task_scope,
                    watch_cloud_task_control,
                )

                control_watch = asyncio.create_task(
                    watch_cloud_task_control(task, cancel_event)
                )
                cloud_reference = await require_cloud_task_scope(task)
                if snapshot := getattr(task, "ai_config_snapshot", None):
                    selection = CloudCodexSelection.model_validate_json(snapshot)
                    if self.cloud_codex_runtime is None:
                        raise RuntimeBindingConflict(
                            "Cloud Codex deployment is unavailable"
                        )
                    if task.current_phase == "resuming_validation":
                        from backend.services.agent_team.cloud_publication import (
                            load_native_validation_checkpoint,
                        )

                        if not resume:
                            raise RuntimeBindingConflict(
                                "Expected a native validation continuation"
                            )
                        async with db_module.async_session() as db:
                            native_validation = await load_native_validation_checkpoint(
                                db, task
                            )
                        if native_validation is None:
                            raise RuntimeBindingConflict(
                                "Native validation checkpoint is unavailable"
                            )
                        await self.cloud_codex_runtime.resolve(selection)
                    native_agent_factory = partial(
                        CloudCodexAgent,
                        runtime=self.cloud_codex_runtime,
                        selection=selection,
                    )
                if task.pr_number is not None:
                    from backend.services.agent_team.cloud_ci_repair import (
                        load_ci_repair_rule,
                    )

                    ci_rule = await load_ci_repair_rule(task)
            if native_validation is None:
                (
                    skills_summary,
                    skills_context,
                    _skills_snapshot,
                ) = await load_skills_context()

            # ── Phase 1: CLONING ──
            await self._update_task(
                task_id,
                status=AgentTeamTaskStatus.CLONING.value,
                current_phase="cloning",
                started_at=_utc_now(),
            )

            git_service = AgentTeamGitWorkspaceService()
            direct_pr = ci_rule is not None or _is_original_pr_task(task)
            if direct_pr:
                workspace_repo_owner, workspace_repo_name, head_branch, head_sha = (
                    _get_original_pr_target(task)
                )
            else:
                workspace_repo_owner = task.repo_owner
                workspace_repo_name = task.repo_name
                head_branch = None
                head_sha = None
            if resume:
                if not task.workspace_path or not task.branch_name:
                    raise RuntimeError("任务缺少可续跑的工作区或分支信息")
                resume_kwargs = {}
                if direct_pr:
                    resume_kwargs = {
                        "expected_remote_branch": head_branch,
                        "expected_remote_sha": head_sha,
                    }
                try:
                    workspace_info = await git_service.resume_workspace(
                        workspace_repo_owner,
                        workspace_repo_name,
                        task.workspace_path,
                        task.branch_name,
                        task.base_branch,
                        task.base_commit_sha,
                        **resume_kwargs,
                    )
                except StalePRHeadError as exc:
                    await self._mark_stale_original_pr_task(task_id, str(exc))
                    return task_id
                if direct_pr and await self._stop_if_stale_original_pr_workspace(
                    task_id,
                    workspace_info,
                    head_sha,
                ):
                    return task_id
            else:
                prepare_kwargs = {}
                if direct_pr:
                    prepare_kwargs = {
                        "workspace_repo_owner": workspace_repo_owner,
                        "workspace_repo_name": workspace_repo_name,
                        "source_branch": head_branch,
                        "source_commit_sha": head_sha,
                    }
                elif is_cloud:
                    prepare_kwargs["pinned_base_sha"] = task.base_commit_sha
                    prepare_kwargs["cloud_operation_id"] = task.billing_operation_id
                workspace_info = await git_service.prepare_workspace(
                    task.repo_owner,
                    task.repo_name,
                    task.source_issue_number,
                    task.source_id,
                    task.base_branch,
                    task.id,
                    task.source_type,
                    **prepare_kwargs,
                )
            if is_cloud and (
                not task.base_commit_sha
                or workspace_info.commit_sha.casefold()
                != task.base_commit_sha.casefold()
            ):
                raise RuntimeError("Cloud workspace differs from the admitted commit")

            # 取消检查点
            if cancel_event.is_set():
                await self._update_task(
                    task_id,
                    status=AgentTeamTaskStatus.CANCELLED.value,
                    current_phase="cancelled",
                    error_message="任务在 CLONING 阶段被取消",
                )
                return task_id

            task_update = {
                "branch_name": workspace_info.branch_name,
                "base_commit_sha": workspace_info.commit_sha,
                "workspace_path": str(workspace_info.workspace),
            }
            if not direct_pr:
                task_update["base_branch"] = workspace_info.default_branch
            await self._update_task(task_id, **task_update)

            workspace = workspace_info.workspace
            repo_owner = task.repo_owner
            repo_name = task.repo_name

            execution_runner = await self._admit_workspace_runner(
                git_service,
                workspace,
                cancel_event=cancel_event,
                task_id=task_id,
            )
            if cancel_event.is_set():
                await self._update_task(
                    task_id,
                    status=AgentTeamTaskStatus.CANCELLED.value,
                    current_phase="cancelled",
                    error_message="任务在 sandbox admission 阶段被取消",
                )
                return task_id

            if native_validation is None:
                # ── Phase 2: EDITING + SELF_REVIEWING (迭代循环) ──
                await self._update_task(
                    task_id,
                    status=AgentTeamTaskStatus.EDITING.value,
                    current_phase="editing",
                )

                sakura_info = await load_sakura_memory(repo_owner, repo_name)
                task_context = build_agent_task_summary(task.summary or "")
                reference_context = (
                    cloud_reference
                    if cloud_reference is not None
                    else await self._load_task_reference_context(task)
                )

                checkpoint = _native_checkpoint(
                    task, str(workspace), fresh=not resume, cloning=True
                )
                resume_cursor = await checkpoint.get_resume_cursor() if resume else None
                native_options = (
                    {"native_agent_factory": native_agent_factory}
                    if native_agent_factory
                    else {}
                )
                loop_service = IterationLoopService(
                    workspace,
                    workspace_service=git_service.workspace_service,
                    task_id=task_id,
                    checkpoint=checkpoint,
                    resume_cursor=resume_cursor,
                    resume_index=task.resume_count or 0,
                    execution_runner=execution_runner,
                    **native_options,
                )
                outcome = await loop_service.run(
                    task_title=task.title,
                    task_summary=task_context,
                    source_type=task.source_type,
                    source_issue_number=task.source_issue_number,
                    sakura_memory=sakura_info["text"],
                    skills_summary=skills_summary,
                    skills_context=skills_context,
                    reference_context=reference_context,
                    dependency_setup=getattr(
                        git_service, "dependency_setup_report", None
                    ),
                    github_repo=sakura_info["github_repo"],
                    sakura_ref=sakura_info["sakura_ref"],
                    cancel_check=cancel_event.is_set,
                    cancel_event=cancel_event,
                )
            else:
                result = native_validation.result
                outcome = IterationOutcome(
                    success=True,
                    reason=result.summary,
                    iterations=native_validation.iteration,
                    fullstack_result=FullStackResult(
                        **result.model_dump(exclude={"workspace_digest", "outcome"})
                    ),
                    modified_files=result.modified_files,
                    total_tool_calls=result.tool_calls_count,
                    prompt_tokens=result.prompt_tokens,
                    completion_tokens=result.completion_tokens,
                )

            # Provider receipts already settled parent/child usage atomically.
            # A resumed result is a report, never another accounting increment.
            accounted_task = await self._load_task(task_id)
            estimated_cost = getattr(accounted_task, "estimated_cost", 0) or 0

            logger.info(
                "Agent 迭代循环完成: success={}, iterations={}, tool_calls={}, "
                "tokens={}+{}, cost={}",
                outcome.success,
                outcome.iterations,
                outcome.total_tool_calls,
                outcome.prompt_tokens,
                outcome.completion_tokens,
                estimated_cost,
            )

            # 迭代循环被取消
            if cancel_event.is_set():
                await self._update_task(
                    task_id,
                    status=AgentTeamTaskStatus.CANCELLED.value,
                    current_phase="cancelled",
                    error_message="任务在 EDITING 阶段被取消",
                )
                return task_id

            if native_validation is None:
                # ── 记录迭代 ──
                await self._save_iteration(
                    task_id=task_id,
                    iteration_number=outcome.iterations,
                    fullstack_result=outcome.fullstack_result,
                    review_result=outcome.review_result,
                    modified_files=outcome.modified_files,
                    workspace=workspace,
                )

            await self._update_task(
                task_id,
                iteration_count=outcome.iterations,
                prompt_tokens=outcome.prompt_tokens,
                completion_tokens=outcome.completion_tokens,
                current_phase="iteration_complete",
            )

            if not outcome.success:
                await self._update_task(
                    task_id,
                    **_runtime_failure_fields(outcome),
                    estimated_cost=estimated_cost,
                )
                return task_id

            # ── Phase 3: VALIDATING ──
            if outcome.success and outcome.modified_files:
                # 取消检查点
                if cancel_event.is_set():
                    await self._update_task(
                        task_id,
                        status=AgentTeamTaskStatus.CANCELLED.value,
                        current_phase="cancelled",
                        error_message="任务在 VALIDATING 阶段被取消",
                    )
                    return task_id

                await self._update_task(
                    task_id,
                    status=AgentTeamTaskStatus.VALIDATING.value,
                    current_phase="validating",
                )

                pr_service = AgentTeamPRService()
                verified_changes = None
                passed_workspace_checks = ()
                if ci_rule is not None:
                    from backend.services.agent_team.cloud_ci_repair import (
                        run_ci_repair_verification,
                    )

                    await self._require_control_capability(
                        task_id, "shell", ("shell.execute",)
                    )
                    verified_changes = await run_ci_repair_verification(
                        task,
                        ci_rule,
                        workspace,
                        git_service.workspace_service,
                        execution_runner,
                        pr_service,
                        cancel_event,
                    )
                elif native_agent_factory is not None:
                    from backend.services.agent_team.cloud_publication import (
                        verify_native_workspace_before_publication,
                    )

                    await require_cloud_task_scope(task)
                    context = ToolContext(
                        str(workspace),
                        git_service.workspace_service,
                        execution_runner=execution_runner,
                        cancel_event=cancel_event,
                    )
                    try:
                        (
                            verified_changes,
                            passed_workspace_checks,
                        ) = await verify_native_workspace_before_publication(
                            task,
                            pr_service,
                            context,
                            outcome.modified_files,
                            recovery=native_validation,
                        )
                    except HookFailure as exc:
                        await self._update_task(
                            task_id,
                            status=AgentTeamTaskStatus.WAITING_HUMAN.value,
                            current_phase="waiting_human",
                            failed_phase="validating",
                            error_message=sanitize_exception_text(exc)[:2000],
                            estimated_cost=estimated_cost,
                        )
                        return task_id
                    if cancel_event.is_set():
                        raise asyncio.CancelledError

                # ── Phase 4: PUSHING ──
                await self._update_task(
                    task_id,
                    status=AgentTeamTaskStatus.PUSHING.value,
                    current_phase="pushing",
                )

                fallback_msg = self._build_commit_message(task, outcome)
                commit_message = fallback_msg
                if native_validation is None:
                    commit_message = await pr_service.generate_commit_message(
                        task_title=task.title,
                        task_summary=task.summary or "",
                        modified_files=outcome.modified_files or [],
                        fullstack_summary=outcome.fullstack_result.summary
                        if outcome.fullstack_result
                        else "",
                        fallback_message=fallback_msg,
                    )
                if commit_message == fallback_msg:
                    logger.info(
                        "Agent commit message: 使用 fallback 模板 (AI 生成未返回)"
                    )
                else:
                    logger.info("Agent commit message: 使用 AI 生成结果")
                push_kwargs = {
                    "workspace": str(workspace),
                    "branch_name": workspace_info.branch_name,
                    "commit_message": commit_message,
                    "repo_owner": repo_owner,
                    "repo_name": repo_name,
                }
                if direct_pr:
                    push_kwargs.update(
                        {
                            "target_repo_owner": workspace_repo_owner,
                            "target_repo_name": workspace_repo_name,
                            "target_branch_name": head_branch,
                            "expected_head_sha": head_sha,
                        }
                    )
                elif is_cloud:
                    if not task.base_commit_sha:
                        raise RuntimeError("Cloud task has no verified base commit")
                    await require_cloud_task_scope(task, before_publication=True)
                    push_kwargs["new_branch_base_sha"] = task.base_commit_sha
                if is_cloud:
                    from backend.services.agent_team.cloud_publication import (
                        record_cloud_reference_intent,
                    )

                    async def before_reference_write(sha: str) -> None:
                        nonlocal cloud_publishing
                        if ci_rule is not None:
                            await load_ci_repair_rule(task)
                        await record_cloud_reference_intent(task, sha)
                        cloud_publishing = True

                    push_kwargs["before_reference_write"] = before_reference_write
                    if verified_changes is not None:
                        push_kwargs["verified_changes"] = verified_changes
                    if ci_rule is not None:
                        from backend.services.agent_team.cloud_ci_repair import (
                            _validate_change_scope,
                        )

                        push_kwargs["validate_paths"] = lambda paths: (
                            _validate_change_scope(ci_rule, paths)
                        )
                await self._require_control_capability(
                    task_id, "git", ("git.write", "git.push")
                )
                commit_sha = await pr_service.commit_and_push(
                    **push_kwargs,
                )
                if (
                    is_cloud
                    and commit_sha.casefold() == task.base_commit_sha.casefold()
                ):
                    cloud_publishing = False
                    raise RuntimeError("Cloud task produced no publishable changes")

                if direct_pr:
                    if commit_sha.lower() == head_sha.lower():
                        await self._update_task(
                            task_id,
                            status=AgentTeamTaskStatus.WAITING_HUMAN.value,
                            current_phase="waiting_human",
                            estimated_cost=estimated_cost,
                            error_message=_DIRECT_PR_NOOP_MESSAGE,
                        )
                        return task_id
                    if ci_rule is not None:
                        await self._update_task(
                            task_id,
                            status=AgentTeamTaskStatus.WAITING_CI.value,
                            current_phase="waiting_ci",
                            pr_head_sha=commit_sha,
                        )
                        return task_id
                    await self._finalize_original_pr_task(
                        task_id=task_id,
                        task=task,
                        commit_sha=commit_sha,
                        estimated_cost=estimated_cost,
                    )
                    return task_id

                # 等待 GitHub 完成分支索引
                await asyncio.sleep(get_settings().agent_team_branch_index_delay)

                # ── Phase 5: CREATE PR ──
                await self._update_task(
                    task_id,
                    status=AgentTeamTaskStatus.PUSHING.value,
                    current_phase="creating_pr",
                )

                is_draft = is_cloud or await self._resolve_bool_config(
                    "agent_team_draft_pr",
                    get_settings().agent_team_draft_pr,
                )

                # 获取 git diff summary 作为 AI 生成 PR body 的额外上下文
                git_service = AgentTeamGitWorkspaceService()
                diff_summary = ""
                try:
                    diff_summary = await git_service.get_diff_summary(str(workspace))
                except Exception as exc:
                    logger.warning("获取 diff summary 失败: {}", exc)

                # 预计算 fallback body（AI 生成失败时使用）
                completion_summary = (
                    outcome.fullstack_result.summary if outcome.fullstack_result else ""
                )
                fullstack_analysis = completion_summary
                check_summary = ""
                if passed_workspace_checks:
                    identifiers = ", ".join(
                        f"`{hook_id}`" for hook_id in passed_workspace_checks
                    )
                    check_summary = f"Verified workspace checks passed: {identifiers}."
                    fullstack_analysis = "\n\n".join(
                        part for part in (fullstack_analysis, check_summary) if part
                    )
                fallback_body = pr_service.build_pr_body(
                    task_title=task.title,
                    task_summary=completion_summary
                    if native_validation
                    else task.summary or "",
                    fullstack_analysis="" if native_validation else fullstack_analysis,
                    fullstack_plan="",
                    review_summary=outcome.review_result.summary
                    if outcome.review_result
                    else "",
                    iteration_count=outcome.iterations,
                    source_type=task.source_type,
                    source_issue_number=task.source_issue_number,
                )

                pr_body = fallback_body
                pr_title = task.title
                if native_validation is None:
                    # AI 生成 PR body
                    pr_body = await pr_service.generate_pr_body(
                        task_title=task.title,
                        task_summary=task.summary or "",
                        fullstack_analysis=fullstack_analysis,
                        review_summary=outcome.review_result.summary
                        if outcome.review_result
                        else "",
                        review_verdict=outcome.review_result.verdict
                        if outcome.review_result
                        else "",
                        review_score=outcome.review_result.score
                        if outcome.review_result
                        else 0,
                        review_findings=[
                            {
                                "severity": f.severity,
                                "file": f.file,
                                "message": f.message,
                            }
                            for f in (outcome.review_result.findings or [])
                        ]
                        if outcome.review_result
                        else [],
                        modified_files=outcome.modified_files,
                        iteration_count=outcome.iterations,
                        source_type=task.source_type,
                        source_issue_number=task.source_issue_number,
                        diff_summary=diff_summary,
                        fallback_body=fallback_body,
                    )

                    pr_title = await pr_service.generate_pr_title(
                        task_title=task.title,
                        task_summary=task.summary or "",
                        modified_files=outcome.modified_files,
                        review_verdict=outcome.review_result.verdict
                        if outcome.review_result
                        else "",
                        issue_number=task.source_issue_number,
                    )

                publication_options = {}
                if is_cloud:
                    from backend.services.agent_team.cloud_publication import (
                        cloud_publication_marker,
                        record_cloud_draft_intent,
                    )

                    # Use persisted execution data to identify the evidence.
                    # The model's summary is a report, not a verified CI result.
                    report = sanitize_text(
                        getattr(outcome.fullstack_result, "test_result", "") or ""
                    ).strip()
                    validation = [check_summary] if check_summary else []
                    if report:
                        validation.append(f"Agent-reported tests: {report[:2000]}")
                    if not validation:
                        validation.append("No test result was reported.")
                    pr_body += "\n\n### Validation\n" + "\n\n".join(validation)
                    pr_body += (
                        f"\n\nCloud task #{task_id} · base `{task.base_commit_sha}`."
                    )
                    if task.source_issue_number:
                        pr_body += f"\n\nRefs #{task.source_issue_number}"
                    pr_body += f"\n\n{cloud_publication_marker(task)}"
                    pr_body = sanitize_text(pr_body)
                    pr_title = sanitize_text(pr_title)
                    await require_cloud_task_scope(task, before_publication=True)
                    await record_cloud_draft_intent(task, commit_sha, pr_title, pr_body)
                    publication_options["expected_head_sha"] = commit_sha
                await self._require_control_capability(
                    task_id, "github", ("github.write",)
                )
                pr_result = await pr_service.create_pull_request(
                    repo_owner=repo_owner,
                    repo_name=repo_name,
                    title=pr_title,
                    body=pr_body,
                    head_branch=workspace_info.branch_name,
                    base_branch=workspace_info.default_branch,
                    draft=is_draft,
                    **publication_options,
                )

                # ── Phase 6: PR_OPENED / COMPLETED ──
                closed_loop_enabled = not is_cloud and await self._resolve_bool_config(
                    "agent_team_pr_closed_loop_enabled",
                    get_settings().agent_team_pr_closed_loop_enabled,
                )
                await self._update_task(
                    task_id,
                    status=AgentTeamTaskStatus.COMPLETED.value
                    if is_cloud
                    else AgentTeamTaskStatus.PR_OPENED.value,
                    current_phase="completed" if is_cloud else "pr_opened",
                    **({"completed_at": _utc_now()} if is_cloud else {}),
                    pr_number=pr_result.pr_number,
                    pr_url=pr_result.pr_url,
                    pr_head_sha=getattr(pr_result, "head_sha", "") or None,
                    estimated_cost=estimated_cost,
                    error_message=None,
                    failed_phase=None,
                    failed_role=None,
                    rate_limit_reset_at=None,
                )

                if not is_cloud and not closed_loop_enabled:
                    await self._update_task(
                        task_id,
                        status=AgentTeamTaskStatus.COMPLETED.value,
                        current_phase="completed",
                        completed_at=_utc_now(),
                        estimated_cost=estimated_cost,
                        error_message=None,
                        failed_phase=None,
                        failed_role=None,
                        rate_limit_reset_at=None,
                    )

                logger.info(
                    "Agent PR 已创建: task_id={}, pr=#{} ({}) | "
                    "closed_loop={}, iterations={}, tool_calls={}, tokens={}+{}, cost={}",
                    task_id,
                    pr_result.pr_number,
                    pr_result.pr_url,
                    closed_loop_enabled,
                    outcome.iterations,
                    outcome.total_tool_calls,
                    outcome.prompt_tokens,
                    outcome.completion_tokens,
                    estimated_cost,
                )
            else:
                # 迭代未能通过审查
                reason = _format_failure_reason(outcome.reason, outcome.modified_files)

                await self._update_task(
                    task_id,
                    status=AgentTeamTaskStatus.FAILED.value,
                    current_phase="iteration_failed",
                    error_message=reason,
                    failed_phase="iteration_failed",
                    estimated_cost=estimated_cost,
                )
                logger.warning(
                    "Agent 任务失败: task_id={}, reason={} | "
                    "iterations={}, tool_calls={}, tokens={}+{}, cost={}",
                    task_id,
                    reason,
                    outcome.iterations,
                    outcome.total_tool_calls,
                    outcome.prompt_tokens,
                    outcome.completion_tokens,
                    estimated_cost,
                )

        except asyncio.CancelledError:
            cancel_event.set()
            if is_cloud and not cloud_publishing:
                from backend.services.agent_team.cloud_tasks import (
                    CLOUD_RESTART_RECOVERY_PHASE,
                )

                await self._update_task(
                    task_id,
                    status=AgentTeamTaskStatus.PAUSED.value,
                    current_phase=CLOUD_RESTART_RECOVERY_PHASE,
                )
            else:
                await self._update_task(
                    task_id,
                    status=AgentTeamTaskStatus.FAILED.value
                    if cloud_publishing
                    else AgentTeamTaskStatus.CANCELLED.value,
                    current_phase="publication_unknown"
                    if cloud_publishing
                    else "cancelled",
                    failed_phase="publication_unknown" if cloud_publishing else None,
                    error_message="publication_unknown"
                    if cloud_publishing
                    else "cancelled",
                )
            raise
        except Exception as e:
            logger.opt(exception=True).error(
                "Agent 任务异常: task_id={}, error={}", task_id, e
            )
            await self._update_task(
                task_id,
                status=AgentTeamTaskStatus.FAILED.value,
                current_phase="publication_unknown"
                if cloud_publishing
                else "unrecoverable_error",
                error_message=f"{type(e).__name__}: {sanitize_exception_text(e)[:2000]}",
                failed_phase="publication_unknown"
                if cloud_publishing
                else "unrecoverable_error",
                rate_limit_reset_at=_parse_rate_limit_reset_at(str(e)),
            )
        finally:
            if control_watch is not None:
                control_watch.cancel()
                await asyncio.gather(control_watch, return_exceptions=True)
            _cancel_events.pop(task_id, None)
            await self._expire_pending_prompts_if_terminal(task_id)

        return task_id

    @task_logging("agent")
    @billable_record("agent")
    @_agent_execution_capacity
    async def process_external_review_iteration(
        self, task_id: int, review_id: int
    ) -> int:
        """根据 Sakura PR Review 反馈继续同一分支的 Agent 闭环迭代。"""
        cancel_event = _cancel_events.get(task_id)
        if cancel_event is None:
            cancel_event = asyncio.Event()
            _cancel_events[task_id] = cancel_event

        terminal = False
        try:
            task = await self._load_task(task_id)
            if task.status != AgentTeamTaskStatus.ITERATING.value:
                logger.info(
                    "跳过 Agent PR 闭环迭代: task_id={}, status={}",
                    task_id,
                    task.status,
                )
                return task_id

            if not task.workspace_path or not task.branch_name or not task.pr_number:
                terminal = True
                await self._update_task(
                    task_id,
                    status=AgentTeamTaskStatus.WAITING_HUMAN.value,
                    current_phase="waiting_human",
                    error_message="缺少可继续 PR 闭环的 workspace/branch/pr 信息",
                )
                return task_id

            review_feedback = await self._load_sakura_pr_review_feedback(
                task_id,
                review_id,
            )

            git_service = AgentTeamGitWorkspaceService()
            direct_pr = _is_original_pr_task(task)
            if direct_pr:
                (
                    workspace_repo_owner,
                    workspace_repo_name,
                    head_branch,
                    expected_head_sha,
                ) = _get_original_pr_target(task)
            else:
                workspace_repo_owner = task.repo_owner
                workspace_repo_name = task.repo_name
                expected_head_sha = None
            resume_kwargs = {}
            if direct_pr:
                resume_kwargs = {
                    "expected_remote_branch": head_branch,
                    "expected_remote_sha": expected_head_sha,
                }
            try:
                workspace_info = await git_service.resume_workspace(
                    workspace_repo_owner,
                    workspace_repo_name,
                    task.workspace_path,
                    task.branch_name,
                    task.base_branch,
                    task.base_commit_sha,
                    **resume_kwargs,
                )
            except StalePRHeadError as exc:
                terminal = True
                await self._mark_stale_original_pr_task(task_id, str(exc))
                return task_id
            if direct_pr and await self._stop_if_stale_original_pr_workspace(
                task_id,
                workspace_info,
                expected_head_sha,
            ):
                terminal = True
                return task_id

            if cancel_event.is_set():
                terminal = True
                await self._update_task(
                    task_id,
                    status=AgentTeamTaskStatus.CANCELLED.value,
                    current_phase="cancelled",
                    error_message="任务在 PR 闭环恢复阶段被取消",
                )
                return task_id

            execution_runner = await self._admit_workspace_runner(
                git_service,
                workspace_info.workspace,
                cancel_event=cancel_event,
                task_id=task_id,
            )
            if cancel_event.is_set():
                terminal = True
                await self._update_task(
                    task_id,
                    status=AgentTeamTaskStatus.CANCELLED.value,
                    current_phase="cancelled",
                    error_message="任务在 sandbox admission 阶段被取消",
                )
                return task_id

            (
                skills_summary,
                skills_context,
                _skills_snapshot,
            ) = await load_skills_context()
            sakura_info = await load_sakura_memory(task.repo_owner, task.repo_name)
            task_context = build_agent_task_summary(task.summary or "")
            reference_context = await self._load_task_reference_context(task)

            checkpoint = _native_checkpoint(task, task.workspace_path)
            loop_service = IterationLoopService(
                workspace_info.workspace,
                workspace_service=git_service.workspace_service,
                task_id=task_id,
                checkpoint=checkpoint,
                resume_index=task.resume_count or 0,
                execution_runner=execution_runner,
            )
            outcome = await loop_service.run(
                task_title=task.title,
                task_summary=task_context,
                source_type=task.source_type,
                source_issue_number=task.source_issue_number,
                sakura_memory=sakura_info["text"],
                skills_summary=skills_summary,
                skills_context=skills_context,
                reference_context=reference_context,
                dependency_setup=getattr(git_service, "dependency_setup_report", None),
                github_repo=sakura_info["github_repo"],
                sakura_ref=sakura_info["sakura_ref"],
                initial_feedback=review_feedback,
                cancel_check=cancel_event.is_set,
                cancel_event=cancel_event,
                iteration_offset=task.iteration_count or 0,
            )

            (
                new_iteration_count,
                prompt_tokens,
                completion_tokens,
                estimated_cost,
            ) = await self._accumulate_iteration_cost(task, outcome)

            if cancel_event.is_set():
                terminal = True
                await self._update_task(
                    task_id,
                    status=AgentTeamTaskStatus.CANCELLED.value,
                    current_phase="cancelled",
                    iteration_count=new_iteration_count,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    estimated_cost=estimated_cost,
                    error_message="任务在 PR 闭环迭代阶段被取消",
                )
                return task_id

            await self._save_iteration(
                task_id=task_id,
                iteration_number=new_iteration_count,
                fullstack_result=outcome.fullstack_result,
                review_result=outcome.review_result,
                modified_files=outcome.modified_files,
                workspace=workspace_info.workspace,
            )
            await self._update_task(
                task_id,
                iteration_count=new_iteration_count,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                current_phase="iteration_complete",
            )

            if not outcome.success:
                terminal = True
                await self._update_task(
                    task_id,
                    **_runtime_failure_fields(outcome),
                    estimated_cost=estimated_cost,
                )
                return task_id

            if not outcome.modified_files:
                terminal = True
                await self._update_task(
                    task_id,
                    status=AgentTeamTaskStatus.WAITING_HUMAN.value,
                    current_phase="waiting_human",
                    estimated_cost=estimated_cost,
                    error_message="Agent 未根据 Sakura PR Review 产生新修改",
                )
                return task_id

            await self._update_task(
                task_id,
                status=AgentTeamTaskStatus.VALIDATING.value,
                current_phase="validating",
            )

            await self._update_task(
                task_id,
                status=AgentTeamTaskStatus.PUSHING.value,
                current_phase="pushing",
            )
            pr_service = AgentTeamPRService()
            fallback_msg = self._build_commit_message(task, outcome)
            commit_message = await pr_service.generate_commit_message(
                task_title=task.title,
                task_summary=task.summary or "",
                modified_files=outcome.modified_files or [],
                fullstack_summary=outcome.fullstack_result.summary
                if outcome.fullstack_result
                else "",
                review_feedback=review_feedback,
                fallback_message=fallback_msg,
            )
            if commit_message == fallback_msg:
                logger.info("Agent PR 闭环 commit message: 使用 fallback 模板")
            else:
                logger.info("Agent PR 闭环 commit message: 使用 AI 生成结果")
            push_kwargs = {
                "workspace": str(workspace_info.workspace),
                "branch_name": task.branch_name,
                "commit_message": commit_message,
                "repo_owner": task.repo_owner,
                "repo_name": task.repo_name,
            }
            if direct_pr:
                push_kwargs.update(
                    {
                        "target_repo_owner": workspace_repo_owner,
                        "target_repo_name": workspace_repo_name,
                        "target_branch_name": head_branch,
                        "expected_head_sha": expected_head_sha,
                    }
                )
            await self._require_control_capability(
                task_id, "git", ("git.write", "git.push")
            )
            new_sha = await pr_service.commit_and_push(**push_kwargs)

            if direct_pr and new_sha.lower() == expected_head_sha.lower():
                terminal = True
                await self._update_task(
                    task_id,
                    status=AgentTeamTaskStatus.WAITING_HUMAN.value,
                    current_phase="waiting_human",
                    estimated_cost=estimated_cost,
                    error_message=_DIRECT_PR_NOOP_MESSAGE,
                )
                return task_id

            await self._update_pr_body(pr_service, task, outcome, new_iteration_count)

            await self._update_task(
                task_id,
                status=AgentTeamTaskStatus.EXTERNAL_REVIEWING.value,
                current_phase="external_reviewing",
                pr_head_sha=new_sha,
                iteration_count=new_iteration_count,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                estimated_cost=estimated_cost,
                error_message=None,
                failed_phase=None,
                failed_role=None,
                rate_limit_reset_at=None,
            )
            return task_id
        except asyncio.CancelledError:
            terminal = True
            cancel_event.set()
            await self._update_task(
                task_id,
                status=AgentTeamTaskStatus.CANCELLED.value,
                current_phase="cancelled",
                error_message="cancelled",
            )
            raise
        except Exception as e:
            terminal = True
            logger.opt(exception=True).error(
                "Agent PR 闭环迭代异常: task_id={}, review_id={}, error={}",
                task_id,
                review_id,
                e,
            )
            await self._update_task(
                task_id,
                status=AgentTeamTaskStatus.FAILED.value,
                current_phase="unrecoverable_error",
                error_message=f"{type(e).__name__}: {e}",
                failed_phase="unrecoverable_error",
                rate_limit_reset_at=_parse_rate_limit_reset_at(str(e)),
            )
            return task_id
        finally:
            _cancel_events.pop(task_id, None)
            if terminal:
                await self._expire_pending_prompts_if_terminal(task_id)

    @task_logging("agent")
    @billable_record("agent")
    @_agent_execution_capacity
    async def process_human_followup_iteration(self, task_id: int) -> int:
        """管理员后续要求：复用同一 worktree/branch/PR 继续迭代。

        由 submit_user_prompt 在可续跑终态时调度。
        """
        cancel_event = _cancel_events.get(task_id)
        if cancel_event is None:
            cancel_event = asyncio.Event()
            _cancel_events[task_id] = cancel_event

        terminal = False
        try:
            task = await self._load_task(task_id)
            if task.status != AgentTeamTaskStatus.ITERATING.value:
                logger.info(
                    "跳过 Agent follow-up: task_id={}, status={}",
                    task_id,
                    task.status,
                )
                return task_id

            if not task.workspace_path or not task.branch_name or not task.pr_number:
                terminal = True
                await self._update_task(
                    task_id,
                    status=AgentTeamTaskStatus.WAITING_HUMAN.value,
                    current_phase="waiting_human",
                    error_message="缺少可继续 follow-up 的 workspace/branch/pr 信息",
                )
                return task_id

            # 恢复 workspace
            git_service = AgentTeamGitWorkspaceService()
            direct_pr = _is_original_pr_task(task)
            if direct_pr:
                (
                    workspace_repo_owner,
                    workspace_repo_name,
                    head_branch,
                    expected_head_sha,
                ) = _get_original_pr_target(task)
            else:
                workspace_repo_owner = task.repo_owner
                workspace_repo_name = task.repo_name
                head_branch = None
                expected_head_sha = None
            resume_kwargs = {}
            if direct_pr:
                resume_kwargs = {
                    "expected_remote_branch": head_branch,
                    "expected_remote_sha": expected_head_sha,
                }
            try:
                workspace_info = await git_service.resume_workspace(
                    workspace_repo_owner,
                    workspace_repo_name,
                    task.workspace_path,
                    task.branch_name,
                    task.base_branch,
                    task.base_commit_sha,
                    **resume_kwargs,
                )
            except StalePRHeadError as exc:
                terminal = True
                await self._mark_stale_original_pr_task(task_id, str(exc))
                return task_id
            if direct_pr and await self._stop_if_stale_original_pr_workspace(
                task_id,
                workspace_info,
                expected_head_sha,
            ):
                terminal = True
                return task_id

            if cancel_event.is_set():
                terminal = True
                await self._update_task(
                    task_id,
                    status=AgentTeamTaskStatus.CANCELLED.value,
                    current_phase="cancelled",
                    error_message="任务在 follow-up 恢复阶段被取消",
                )
                return task_id

            execution_runner = await self._admit_workspace_runner(
                git_service,
                workspace_info.workspace,
                cancel_event=cancel_event,
                task_id=task_id,
            )
            if cancel_event.is_set():
                terminal = True
                await self._update_task(
                    task_id,
                    status=AgentTeamTaskStatus.CANCELLED.value,
                    current_phase="cancelled",
                    error_message="任务在 sandbox admission 阶段被取消",
                )
                return task_id

            (
                skills_summary,
                skills_context,
                _skills_snapshot,
            ) = await load_skills_context()
            sakura_info = await load_sakura_memory(task.repo_owner, task.repo_name)
            task_context = build_agent_task_summary(task.summary or "")
            reference_context = await self._load_task_reference_context(task)

            checkpoint = _native_checkpoint(task, task.workspace_path)
            loop_service = IterationLoopService(
                workspace_info.workspace,
                workspace_service=git_service.workspace_service,
                task_id=task_id,
                checkpoint=checkpoint,
                resume_index=task.resume_count or 0,
                execution_runner=execution_runner,
            )

            # follow-up 的 initial_feedback 留空，由 _consume_pending_prompts 消费管理员要求
            outcome = await loop_service.run(
                task_title=task.title,
                task_summary=task_context,
                source_type=task.source_type,
                source_issue_number=task.source_issue_number,
                sakura_memory=sakura_info["text"],
                skills_summary=skills_summary,
                skills_context=skills_context,
                reference_context=reference_context,
                dependency_setup=getattr(git_service, "dependency_setup_report", None),
                github_repo=sakura_info["github_repo"],
                sakura_ref=sakura_info["sakura_ref"],
                cancel_check=cancel_event.is_set,
                cancel_event=cancel_event,
                iteration_offset=task.iteration_count or 0,
            )

            (
                new_iteration_count,
                prompt_tokens,
                completion_tokens,
                estimated_cost,
            ) = await self._accumulate_iteration_cost(task, outcome)

            if cancel_event.is_set():
                terminal = True
                await self._update_task(
                    task_id,
                    status=AgentTeamTaskStatus.CANCELLED.value,
                    current_phase="cancelled",
                    iteration_count=new_iteration_count,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    estimated_cost=estimated_cost,
                    error_message="任务在 follow-up 迭代阶段被取消",
                )
                return task_id

            await self._save_iteration(
                task_id=task_id,
                iteration_number=new_iteration_count,
                fullstack_result=outcome.fullstack_result,
                review_result=outcome.review_result,
                modified_files=outcome.modified_files,
                workspace=workspace_info.workspace,
            )
            await self._update_task(
                task_id,
                iteration_count=new_iteration_count,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                current_phase="followup_complete",
            )

            if not outcome.success:
                terminal = True
                await self._update_task(
                    task_id,
                    **_runtime_failure_fields(outcome),
                    estimated_cost=estimated_cost,
                )
                return task_id

            if not outcome.modified_files:
                terminal = True
                await self._update_task(
                    task_id,
                    status=AgentTeamTaskStatus.WAITING_HUMAN.value,
                    current_phase="waiting_human",
                    estimated_cost=estimated_cost,
                    error_message="Agent 未根据管理员要求产生新修改",
                )
                return task_id

            # push 到同一 Agent PR 分支
            await self._update_task(
                task_id,
                status=AgentTeamTaskStatus.VALIDATING.value,
                current_phase="validating",
            )

            await self._update_task(
                task_id,
                status=AgentTeamTaskStatus.PUSHING.value,
                current_phase="pushing",
            )
            pr_service = AgentTeamPRService()
            fallback_msg = self._build_commit_message(task, outcome)
            commit_message = await pr_service.generate_commit_message(
                task_title=task.title,
                task_summary=task.summary or "",
                modified_files=outcome.modified_files or [],
                fullstack_summary=outcome.fullstack_result.summary
                if outcome.fullstack_result
                else "",
                fallback_message=fallback_msg,
            )
            push_kwargs = {
                "workspace": str(workspace_info.workspace),
                "branch_name": task.branch_name,
                "commit_message": commit_message,
                "repo_owner": task.repo_owner,
                "repo_name": task.repo_name,
            }
            if direct_pr:
                push_kwargs.update(
                    {
                        "target_repo_owner": workspace_repo_owner,
                        "target_repo_name": workspace_repo_name,
                        "target_branch_name": head_branch,
                        "expected_head_sha": expected_head_sha,
                    }
                )
            await self._require_control_capability(
                task_id, "git", ("git.write", "git.push")
            )
            new_sha = await pr_service.commit_and_push(**push_kwargs)

            if direct_pr and new_sha.lower() == expected_head_sha.lower():
                terminal = True
                await self._update_task(
                    task_id,
                    status=AgentTeamTaskStatus.WAITING_HUMAN.value,
                    current_phase="waiting_human",
                    estimated_cost=estimated_cost,
                    error_message=_DIRECT_PR_NOOP_MESSAGE,
                )
                return task_id

            await self._update_pr_body(pr_service, task, outcome, new_iteration_count)

            await self._update_task(
                task_id,
                status=AgentTeamTaskStatus.EXTERNAL_REVIEWING.value,
                current_phase="external_reviewing",
                pr_head_sha=new_sha,
                iteration_count=new_iteration_count,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                estimated_cost=estimated_cost,
                error_message=None,
                failed_phase=None,
                failed_role=None,
                rate_limit_reset_at=None,
            )
            return task_id
        except asyncio.CancelledError:
            terminal = True
            cancel_event.set()
            await self._update_task(
                task_id,
                status=AgentTeamTaskStatus.CANCELLED.value,
                current_phase="cancelled",
                error_message="cancelled",
            )
            raise
        except Exception as e:
            terminal = True
            logger.opt(exception=True).error(
                "Agent follow-up 迭代异常: task_id={}, error={}",
                task_id,
                e,
            )
            await self._update_task(
                task_id,
                status=AgentTeamTaskStatus.FAILED.value,
                current_phase="unrecoverable_error",
                error_message=f"{type(e).__name__}: {e}",
                failed_phase="unrecoverable_error",
                rate_limit_reset_at=_parse_rate_limit_reset_at(str(e)),
            )
            return task_id
        finally:
            _cancel_events.pop(task_id, None)
            if terminal:
                await self._expire_pending_prompts_if_terminal(task_id)

    # ── 辅助方法 ──────────────────────────────────────────

    async def _stop_if_stale_original_pr_workspace(
        self,
        task_id: int,
        workspace_info,
        expected_head_sha: str | None,
    ) -> bool:
        """在 direct PR 闭环启动前阻止使用落后于远端 head 的旧代码树。"""
        if not expected_head_sha:
            return False
        actual_sha = str(getattr(workspace_info, "commit_sha", "") or "")
        if actual_sha.lower() == expected_head_sha.lower():
            return False

        message = (
            "原 PR head 已在 Agent 执行期间被其他提交推进，当前工作区已过期；"
            "旧 Agent 任务已终止，请重新触发 /agent"
        )
        await self._mark_stale_original_pr_task(task_id, message)
        logger.warning(
            "跳过过期的原 PR Agent workspace: task_id={}, local={}, expected={}",
            task_id,
            actual_sha[:12] or "(empty)",
            expected_head_sha[:12],
        )
        return True

    async def _mark_stale_original_pr_task(
        self,
        task_id: int,
        message: str,
    ) -> None:
        """将过期 direct-PR 工作区标记为允许重建的失败终态。"""
        await self._update_task(
            task_id,
            status=AgentTeamTaskStatus.FAILED.value,
            current_phase="workspace_stale",
            error_message=message,
            failed_phase="workspace_stale",
        )

    async def _load_task_reference_context(self, task: AgentTeamTask) -> str:
        """Rebuild source material for ``<reference_context>`` at run time."""
        try:
            async with db_module.async_session() as session:
                return await load_agent_task_reference_context(
                    session,
                    source_type=task.source_type,
                    source_id=task.source_id,
                    repo_owner=task.repo_owner,
                    repo_name=task.repo_name,
                    repo_full_name=task.repo_full_name,
                    issue_number=task.source_issue_number,
                )
        except Exception as exc:
            logger.debug(
                "加载 Agent 任务引用上下文失败，继续使用用户目标: task_id={}, error={}",
                task.id,
                exc,
            )
            return ""

    async def _accumulate_iteration_cost(
        self, task: AgentTeamTask, outcome
    ) -> tuple[int, int, int, int]:
        """Read settled totals; only the iteration counter is additive here."""
        new_iteration_count = (task.iteration_count or 0) + outcome.iterations
        current = await self._load_task(task.id)
        return (
            new_iteration_count,
            current.prompt_tokens or 0,
            current.completion_tokens or 0,
            current.estimated_cost or 0,
        )

    async def _finalize_original_pr_task(
        self,
        *,
        task_id: int,
        task: AgentTeamTask,
        commit_sha: str,
        estimated_cost: int,
    ) -> None:
        """Record a commit pushed to the original PR instead of opening a PR."""

        pr_number = getattr(task, "pr_number", None) or getattr(
            task, "source_issue_number", None
        )
        if not pr_number:
            raise RuntimeError("原 PR 任务缺少 PR number，无法记录提交结果")
        pr_url = getattr(task, "pr_url", None) or _build_github_pr_url(
            task.repo_full_name, pr_number
        )
        closed_loop_enabled = await self._resolve_bool_config(
            "agent_team_pr_closed_loop_enabled",
            get_settings().agent_team_pr_closed_loop_enabled,
        )

        await self._update_task(
            task_id,
            status=AgentTeamTaskStatus.PR_OPENED.value,
            current_phase="pr_opened",
            pr_number=pr_number,
            pr_url=pr_url,
            pr_head_sha=commit_sha,
            estimated_cost=estimated_cost,
            error_message=None,
            failed_phase=None,
            failed_role=None,
            rate_limit_reset_at=None,
        )
        if not closed_loop_enabled:
            await self._update_task(
                task_id,
                status=AgentTeamTaskStatus.COMPLETED.value,
                current_phase="completed",
                completed_at=_utc_now(),
                estimated_cost=estimated_cost,
                error_message=None,
                failed_phase=None,
                failed_role=None,
                rate_limit_reset_at=None,
            )

        logger.info(
            "Agent 已直接更新原 PR: task_id={}, pr=#{}, commit={} | "
            "closed_loop={}, no replacement PR",
            task_id,
            pr_number,
            commit_sha[:8],
            closed_loop_enabled,
        )

    async def _update_pr_body(
        self,
        pr_service: AgentTeamPRService,
        task: AgentTeamTask,
        outcome,
        new_iteration_count: int,
    ) -> None:
        """更新已有 PR body。

        尽力而为语义：失败仅 logger.warning，不向调用方传播异常。
        """
        if _is_original_pr_task(task):
            # The original PR belongs to the contributor.  Direct Agent fixes
            # must not replace its description with the generated Agent PR
            # body; only the head branch is updated.
            return
        try:
            fallback_body = pr_service.build_pr_body(
                task_title=task.title,
                task_summary=task.summary or "",
                fullstack_analysis=outcome.fullstack_result.summary
                if outcome.fullstack_result
                else "",
                fullstack_plan="",
                review_summary=outcome.review_result.summary
                if outcome.review_result
                else "",
                iteration_count=new_iteration_count,
                source_type=task.source_type,
                source_issue_number=task.source_issue_number,
            )
            body = await pr_service.generate_pr_body(
                task_title=task.title,
                task_summary=task.summary or "",
                fullstack_analysis=outcome.fullstack_result.summary
                if outcome.fullstack_result
                else "",
                review_summary=outcome.review_result.summary
                if outcome.review_result
                else "",
                review_verdict=outcome.review_result.verdict
                if outcome.review_result
                else "",
                review_score=outcome.review_result.score
                if outcome.review_result
                else 0,
                review_findings=[],
                modified_files=outcome.modified_files or [],
                iteration_count=new_iteration_count,
                source_type=task.source_type,
                source_issue_number=task.source_issue_number,
                fallback_body=fallback_body,
            )
            await self._require_control_capability(task.id, "github", ("github.write",))
            await pr_service.update_pull_request_body(
                repo_owner=task.repo_owner,
                repo_name=task.repo_name,
                pr_number=task.pr_number,
                body=body,
            )
        except Exception as exc:
            logger.warning("更新 Agent PR body 失败: {}", exc)

    async def _expire_pending_prompts_if_terminal(self, task_id: int) -> None:
        try:
            task = await self._load_task(task_id)
        except Exception as exc:
            logger.debug("检查 Agent pending prompts 过期状态失败: {}", exc)
            return
        if task.status in {
            AgentTeamTaskStatus.COMPLETED.value,
            AgentTeamTaskStatus.FAILED.value,
            AgentTeamTaskStatus.CANCELLED.value,
            AgentTeamTaskStatus.ABANDONED.value,
        } and not (
            task.status == AgentTeamTaskStatus.FAILED.value
            and "guidance_admission_failed" in str(task.error_message or "")
        ):
            await self._expire_pending_prompts(task_id)

    async def _load_sakura_pr_review_feedback(
        self, task_id: int, review_id: int
    ) -> str:
        """读取 Sakura PR Review 反馈内容。"""
        from sqlalchemy import select

        async with db_module.async_session() as session:
            result = await session.execute(
                select(AgentTeamFeedback.content).where(
                    AgentTeamFeedback.task_id == task_id,
                    AgentTeamFeedback.source
                    == AgentTeamFeedbackSource.SAKURA_PR_REVIEW.value,
                    AgentTeamFeedback.external_id == f"pr_review:{review_id}",
                )
            )
            return result.scalar_one_or_none() or ""

    async def _expire_pending_prompts(self, task_id: int) -> None:
        """Expire unsent prompts and retain uncertainties from interrupted deliveries."""
        from sqlalchemy import case, update

        async with db_module.async_session() as session:
            await session.execute(
                update(AgentTeamUserPrompt)
                .where(
                    AgentTeamUserPrompt.task_id == task_id,
                    AgentTeamUserPrompt.status.in_(("pending", "sending")),
                )
                .values(
                    status=case(
                        (AgentTeamUserPrompt.status == "sending", "unconfirmed"),
                        else_="expired",
                    )
                )
            )
            await session.commit()

    async def _load_task(self, task_id: int) -> AgentTeamTask:
        async with db_module.async_session() as session:
            from sqlalchemy import select

            result = await session.execute(
                select(AgentTeamTask).where(AgentTeamTask.id == task_id)
            )
            task = result.scalar_one_or_none()
            if not task:
                raise ValueError(f"AgentTeamTask 不存在: {task_id}")
            return task

    async def _update_task(self, task_id: int, **kwargs) -> None:
        # Accounting belongs exclusively to checkpoint.record_usage. Status
        # updates may carry an old snapshot after a child commits new usage.
        for field in ("prompt_tokens", "completion_tokens", "estimated_cost"):
            kwargs.pop(field, None)
        async with db_module.async_session() as session:
            from sqlalchemy import select

            result = await session.execute(
                select(AgentTeamTask)
                .where(AgentTeamTask.id == task_id)
                .with_for_update()
            )
            task = result.scalar_one_or_none()
            if not task:
                return
            if task.source_type == AgentTeamSourceType.CLOUD.value:
                billing = get_billing_context()
                generation = current_cloud_delivery_generation()
                if (
                    billing is not None
                    and billing.operation_id != task.billing_operation_id
                ) or (generation is not None and generation != task.resume_count):
                    if kwargs.get("status") in {"cancelled", "failed"}:
                        return  # The next attempt owns this task carrier.
                    raise asyncio.CancelledError
                if task.status in {"paused", "cancelled"} or task.failed_phase in {
                    "worker_interrupted",
                    "publication_unknown",
                }:
                    if kwargs.get("status") not in {"cancelled", "failed"}:
                        raise asyncio.CancelledError
                    return  # Keep the committed control or reconciliation state.
            for key, value in kwargs.items():
                if hasattr(task, key):
                    setattr(task, key, value)
            task.updated_at = _utc_now()
            await session.commit()

        # SSE: 通知前端任务状态/阶段变更
        if "status" in kwargs or "current_phase" in kwargs:
            try:
                from backend.webui.sse import publish_event

                await publish_event(
                    "agent:task_updated",
                    {
                        "task_id": task_id,
                        "status": kwargs.get("status"),
                        "current_phase": kwargs.get("current_phase"),
                    },
                )
            except Exception as exc:
                logger.debug("SSE 发布任务更新事件失败: {}", exc)

    async def _save_iteration(
        self,
        task_id: int,
        iteration_number: int,
        fullstack_result=None,
        review_result=None,
        modified_files: list[str] | None = None,
        workspace: str | Path | None = None,
    ) -> None:
        patch_stats = (
            await self._collect_patch_file_stats(workspace) if workspace else {}
        )
        async with db_module.async_session() as session:
            iteration = AgentTeamIteration(
                task_id=task_id,
                iteration_number=iteration_number,
                fullstack_plan=fullstack_result.summary if fullstack_result else None,
                fullstack_result=json.dumps(
                    {
                        "success": fullstack_result.success,
                        "modified_files": fullstack_result.modified_files,
                        "risk_level": fullstack_result.risk_level,
                        "tool_calls_count": fullstack_result.tool_calls_count,
                    },
                    ensure_ascii=False,
                )
                if fullstack_result
                else None,
                professional_review=review_result.summary if review_result else None,
                review_passed=1 if (review_result and review_result.passed) else 0,
                decision=review_result.verdict if review_result else None,
                diff_summary="\n".join(modified_files or []),
                completed_at=_utc_now(),
            )
            session.add(iteration)
            await session.flush()

            # 保存 patch 文件记录。AI 可能返回 ./path 或 Windows 分隔符，需归一化匹配 Git 统计；
            # 如果 AI 没有返回文件列表但 Git 有变更，也回落到 Git 真实变更集合。
            tracked_files = _merge_modified_files(modified_files or [], patch_stats)
            for file_path in tracked_files:
                stats = patch_stats.get(file_path, {})
                patch = AgentTeamPatchFile(
                    iteration_id=iteration.id,
                    file_path=file_path,
                    change_type=stats.get("change_type", "modify"),
                    additions=stats.get("additions", 0),
                    deletions=stats.get("deletions", 0),
                )
                session.add(patch)

            await session.commit()

    async def _collect_patch_file_stats(
        self, workspace: str | Path | None
    ) -> dict[str, dict]:
        """读取工作区未提交变更的逐文件行数统计。"""
        if workspace is None:
            return {}
        try:
            git_service = AgentTeamGitWorkspaceService()
            return await git_service.get_changed_file_stats(workspace)
        except Exception as exc:
            logger.debug("读取 Agent 变更文件统计失败，使用默认 0: {}", exc)
            return {}

    async def _get_config(self, key: str) -> str | None:
        from backend.core.config import get_dynamic_config

        return await get_dynamic_config(key)

    async def _resolve_bool_config(self, key: str, fallback: bool) -> bool:
        """读取布尔动态配置，保留显式 False。"""
        from backend.services.agent_team.ai_client import resolve_agent_team_bool_config

        return await resolve_agent_team_bool_config(key, fallback)

    def _build_commit_message(self, task, outcome) -> str:
        parts = [f"feat(agent): {task.title}"]
        if outcome.fullstack_result:
            parts.append("")
            parts.append(f"Agent 自动修改（第 {outcome.iterations} 次执行）")
            parts.append(f"修改文件: {', '.join(outcome.modified_files)}")
            if outcome.review_result:
                parts.append(
                    f"审查分数: {outcome.review_result.score}/10 ({outcome.review_result.verdict})"
                )
        return "\n".join(parts)


def _parse_rate_limit_reset_at(error_text: str) -> datetime | None:
    match = re.search(
        r"限额将在\s*(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})\s*重置",
        error_text,
    )
    if not match:
        return None
    try:
        return datetime.strptime(match.group(1), "%Y-%m-%d %H:%M:%S").replace(
            tzinfo=UTC
        )
    except ValueError:
        return None


def _normalize_modified_file_path(file_path: str) -> str:
    normalized = str(file_path).strip().replace("\\", "/")
    while "//" in normalized:
        normalized = normalized.replace("//", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized


def _merge_modified_files(
    modified_files: list[str], patch_stats: dict[str, dict]
) -> list[str]:
    """合并 AI 追踪文件和 Git 真实变更文件，优先保证 UI 有真实变更可展示。"""
    merged = {_normalize_modified_file_path(path) for path in modified_files if path}
    merged.update(patch_stats.keys())
    return sorted(merged)


_worker: AgentTeamWorker | None = None

# 任务取消信号：task_id → asyncio.Event，设置时表示任务应尽快停止
_cancel_events: dict[int, asyncio.Event] = {}


def get_worker() -> AgentTeamWorker:
    global _worker
    if _worker is None:
        _worker = AgentTeamWorker()
    return _worker


async def submit_agent_team_task(task_id: int) -> int:
    return await get_worker().process_task(task_id)


async def resume_agent_team_task(task_id: int) -> int:
    return await get_worker().process_task(task_id, resume=True)


async def submit_agent_team_pr_review_iteration(task_id: int, review_id: int) -> int:
    return await get_worker().process_external_review_iteration(task_id, review_id)


async def submit_agent_team_human_followup(task_id: int) -> int:
    """管理员在 Live View 提交后续要求后，复用同一 worktree/branch/PR 继续迭代。"""
    return await get_worker().process_human_followup_iteration(task_id)


def request_task_cancel(task_id: int, *, create: bool = True) -> None:
    """请求取消指定任务。Worker 在关键阶段会检查此信号。"""
    event = _cancel_events.get(task_id)
    if event is None:
        if create:
            _cancel_events[task_id] = asyncio.Event()
            _cancel_events[task_id].set()
    else:
        event.set()


def is_task_cancel_requested(task_id: int) -> bool:
    """检查任务是否已被请求取消。"""
    event = _cancel_events.get(task_id)
    return event is not None and event.is_set()
