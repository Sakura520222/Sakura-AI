"""Fence and reconcile the exact GitHub write prepared by a cloud attempt."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Literal
from uuid import uuid4

from github import GithubException
from loguru import logger
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select, update

from backend.core.github_app import GitHubAppClient
from backend.core.log_sanitizer import sanitize_text
from backend.core.time_service import now_utc
from backend.models import database
from backend.models.agent_team_models import (
    AgentCloudPublication,
    AgentTeamMessage,
    AgentTeamSession,
    AgentTeamTask,
    AgentTeamTaskStatus,
)
from backend.services.agent_team.codex_approval import approved_file_additions
from backend.services.agent_team.conversation_checkpoint import (
    ConversationCheckpointService,
    RuntimeBindingConflict,
)
from backend.services.agent_team.execution import TrustedGitRunner
from backend.services.agent_team.harness_runtime import create_harness_runtime
from backend.services.agent_team.lifecycle_hooks import HookFailure
from backend.services.agent_team.pr_service import (
    AgentTeamPRService,
    PRCreationResult,
    _ApiCommitChange,
)
from backend.services.agent_team.tool_scheduler import workspace_barrier
from backend.services.agent_team.tools.base import ToolContext
from backend.services.service_execution_capacity import (
    has_live_service_execution_ownership,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

_ATTEMPTS = 3
_CLAIM_SECONDS = 180


def cloud_publication_marker(task: AgentTeamTask) -> str:
    return f"<!-- sakura-cloud-task:{task.id}:{task.resume_count or 0} -->"


@dataclass(frozen=True, slots=True)
class CloudDraft:
    title: str
    body: str


def finalize_cloud_pr_body(
    task: AgentTeamTask,
    body: str,
    *,
    verified_checks: tuple[str, ...] = (),
    reported_tests: str = "",
) -> str:
    validation = []
    if verified_checks:
        identifiers = ", ".join(f"`{check}`" for check in verified_checks)
        validation.append(f"Verified workspace checks passed: {identifiers}.")
    if report := sanitize_text(reported_tests).strip():
        validation.append(f"Agent-reported tests: {report[:2000]}")
    if not validation:
        validation.append("No test result was reported.")
    parts = [
        body,
        "### Validation\n" + "\n\n".join(validation),
        f"Cloud task #{task.id} · base `{task.base_commit_sha}`.",
    ]
    if task.source_issue_number:
        parts.append(f"Refs #{task.source_issue_number}")
    parts.append(cloud_publication_marker(task))
    return sanitize_text("\n\n".join(parts))


def build_verified_cloud_draft(
    task: AgentTeamTask,
    pr_service: AgentTeamPRService,
    changes: list[_ApiCommitChange],
    verified_checks: tuple[str, ...],
) -> CloudDraft:
    """Use the verified change set and check results for the public draft."""
    if not changes:
        raise RuntimeBindingConflict(
            "Cloud draft is missing verified workspace changes"
        )
    files = []
    for change in sorted(changes, key=lambda item: item.path):
        action = "Remove" if change.delete else "Update"
        path = sanitize_text(" ".join(change.path.splitlines()))
        files.append((action, path))
    title = (
        f"{files[0][0]} {files[0][1]}"
        if len(files) == 1
        else f"Update {len(files)} files"
    )[:200]
    descriptions = []
    for action, path in files:
        fence = "`" * (1 + max(map(len, re.findall(r"`+", path)), default=0))
        code = f" {path} " if len(fence) > 1 else path
        descriptions.append(f"- {action} {fence}{code}{fence}.")
    body = pr_service.build_pr_body(
        task_title=title,
        task_summary="\n".join(descriptions),
        fullstack_analysis="",
        fullstack_plan="",
        review_summary="",
        iteration_count=task.iteration_count or 0,
        source_type=task.source_type,
    )
    return CloudDraft(
        title, finalize_cloud_pr_body(task, body, verified_checks=verified_checks)
    )


class _NativeCompletion(BaseModel):
    model_config = ConfigDict(strict=True)

    success: Literal[True]
    outcome: Literal["success"]
    summary: str
    modified_files: list[str] = Field(min_length=1)
    risk_level: str
    test_result: str
    tool_calls_count: int = Field(ge=0)
    prompt_tokens: int = Field(ge=0)
    completion_tokens: int = Field(ge=0)
    workspace_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


@dataclass(frozen=True, slots=True)
class NativeValidationCheckpoint:
    result: _NativeCompletion
    workspace_identity: str
    digest: str
    iteration: int


def _workspace_digest(changes: list[_ApiCommitChange]) -> str:
    contents = sorted(
        (
            change.path,
            change.mode,
            change.delete,
            hashlib.sha256(change.content).hexdigest()
            if change.content is not None
            else "",
        )
        for change in changes
    )
    return hashlib.sha256(
        json.dumps(contents, separators=(",", ":")).encode()
    ).hexdigest()


async def _completed_native_session(db: AsyncSession, task: AgentTeamTask):
    binding = await ConversationCheckpointService._load_runtime_binding(db, task.id)
    if (
        binding is None
        or binding["backend"] != "codex_app_server"
        or binding["operation_id"] != task.billing_operation_id
        or not task.ai_config_snapshot
    ):
        return None
    # Resuming advances both counters while the original edit keeps its binding.
    continuations = (task.resume_count or 0) - binding["resume_count"]
    if (
        continuations < 0
        or task.execution_round != binding["execution_round"] + continuations
    ):
        return None
    row = await db.get(AgentTeamSession, binding["checkpoint_session_id"])
    if (
        row is None
        or row.task_id != task.id
        or row.role_name != "agent"
        or row.status != "completed"
        or row.iteration_number != task.iteration_count
        or not row.result_payload
    ):
        return None
    try:
        selection = json.loads(task.ai_config_snapshot)
        if (
            not isinstance(selection, dict)
            or selection.get("pin") != binding["runtime_pin"]
        ):
            return None
        result = _NativeCompletion.model_validate_json(row.result_payload)
    except json.JSONDecodeError, ValidationError:
        return None
    return row, binding, result


async def _validation_effects_settled(db: AsyncSession, task_id: int) -> bool:
    records = await db.scalars(
        select(AgentTeamMessage.message_json)
        .join(AgentTeamSession, AgentTeamSession.id == AgentTeamMessage.session_id)
        .where(
            AgentTeamSession.task_id == task_id,
            AgentTeamSession.role_name == "harness_control",
            AgentTeamMessage.role == "audit",
        )
        .order_by(AgentTeamMessage.id)
    )
    pending: set[str] = set()
    for raw in records:
        try:
            event = json.loads(raw).get("metadata", {}).get("harness_event", {})
        except json.JSONDecodeError, AttributeError:
            return False
        if not isinstance(event, dict):
            return False
        if event.get("kind") != "hook_effect" or event.get("event") != "before_finish":
            continue
        effect_id = event.get("effect_id")
        if not isinstance(effect_id, str) or not effect_id:
            return False
        if event.get("status") == "admitted":
            pending.add(effect_id)
        elif event.get("status") == "completed" and effect_id in pending:
            pending.remove(effect_id)
        else:
            return False
    return not pending


async def load_native_validation_checkpoint(
    db: AsyncSession, task: AgentTeamTask
) -> NativeValidationCheckpoint | None:
    """Recover a completed edit without reopening its native turn or replaying a write."""
    if (
        task.pr_number is not None
        or not task.workspace_path
        or not task.branch_name
        or not task.base_commit_sha
        or (await db.get(AgentCloudPublication, task.id)) is not None
    ):
        return None
    completed = await _completed_native_session(db, task)
    if completed is None or not await _validation_effects_settled(db, task.id):
        return None
    row, binding, result = completed
    digest = result.workspace_digest
    if digest is None:
        additions = await approved_file_additions(db, binding)
        if additions is None or additions.keys() != set(result.modified_files):
            return None
        digest = _workspace_digest(
            [
                _ApiCommitChange(path, "100644", content)
                for path, content in additions.items()
            ]
        )
    return NativeValidationCheckpoint(
        result, binding["workspace_identity"], digest, row.iteration_number
    )


async def _seal_native_workspace(
    task: AgentTeamTask, changes: list[_ApiCommitChange]
) -> None:
    async with database.async_session() as db:
        current = await db.get(AgentTeamTask, task.id, with_for_update=True)
        if (
            current is None
            or current.status != "validating"
            or current.billing_operation_id != task.billing_operation_id
            or current.resume_count != task.resume_count
        ):
            raise RuntimeBindingConflict("Native validation no longer owns the task")
        completed = await _completed_native_session(db, current)
        if completed is None:
            raise RuntimeBindingConflict(
                "Completed native workspace checkpoint is missing"
            )
        row, binding, result = completed
        if (
            binding["resume_count"] != current.resume_count
            or not await ConversationCheckpointService._runtime_lease_live(
                db, binding["ownership_token"], current.billing_operation_id
            )
            or {change.path for change in changes} != set(result.modified_files)
        ):
            raise RuntimeBindingConflict(
                "Native validation checkpoint does not match the task"
            )
        payload = json.loads(row.result_payload)
        digest = _workspace_digest(changes)
        if result.workspace_digest and result.workspace_digest != digest:
            raise RuntimeBindingConflict("Native workspace changed after checkpointing")
        payload["workspace_digest"] = digest
        row.result_payload = json.dumps(payload, ensure_ascii=False)
        await db.commit()


async def verify_native_workspace_before_publication(
    task: AgentTeamTask,
    publisher: AgentTeamPRService,
    context: ToolContext,
    modified_files: list[str],
    *,
    recovery: NativeValidationCheckpoint | None = None,
) -> tuple[list[_ApiCommitChange], tuple[str, ...]]:
    """Check native file receipts and run the shared completion checks on that snapshot."""
    git = TrustedGitRunner(context.workspace, context.workspace_service)
    checkpoint = ConversationCheckpointService(task.id)
    harness = create_harness_runtime(
        audit=checkpoint.record_control_event, task_id=task.id
    )
    try:
        async with workspace_barrier(context.workspace).hold(True):
            changes = await publisher._collect_changes_for_api_commit(git)
            if {change.path for change in changes} != set(modified_files):
                raise RuntimeBindingConflict(
                    "Native workspace changes differ from the Git receipts"
                )
            if recovery is None:
                await _seal_native_workspace(task, changes)
            elif (
                getattr(context.execution_runner, "workspace_key", None)
                != recovery.workspace_identity
                or _workspace_digest(changes) != recovery.digest
            ):
                raise RuntimeBindingConflict(
                    "Native workspace changed after checkpointing"
                )
            plan = await harness.hooks.plan()
            passed = await harness.hooks.emit(
                "before_finish", context, plan=plan, workspace_locked=True
            )
            if any(
                item.event == "before_finish" and item.kind == "command"
                for item in plan
            ):
                if await publisher._collect_changes_for_api_commit(git) != changes:
                    raise HookFailure(
                        "Workspace verification changed files prepared for publication"
                    )
        return changes, passed
    finally:
        await harness.close()


async def record_cloud_reference_intent(
    task: AgentTeamTask, sha: str, *, draft: CloudDraft | None = None
) -> None:
    from backend.services.agent_team.cloud_tasks import require_cloud_task_scope

    await require_cloud_task_scope(task, before_publication=True)
    if not re.fullmatch(r"[a-f0-9]{40}", sha.lower()):
        raise RuntimeError("Invalid cloud publication commit")
    if draft is not None and cloud_publication_marker(task) not in draft.body:
        raise RuntimeError("Cloud Draft PR lacks matching reference evidence")
    async with database.async_session() as db:
        current = await db.get(AgentTeamTask, task.id, with_for_update=True)
        if (
            current is None
            or current.status != "pushing"
            or current.resume_count != task.resume_count
            or current.billing_operation_id != task.billing_operation_id
        ):
            raise RuntimeError("Cloud publication attempt no longer owns the task")
        proof = await db.get(AgentCloudPublication, task.id)
        if proof is not None:
            raise RuntimeError("Cloud task already prepared a GitHub write")
        db.add(
            AgentCloudPublication(
                task_id=task.id,
                generation=task.resume_count,
                operation_id=task.billing_operation_id,
                commit_sha=sha.lower(),
                candidate_pr_number=task.pr_number,
                pr_title=draft.title[:500] if draft else None,
                pr_body=draft.body if draft else None,
            )
        )
        await db.commit()


async def record_cloud_draft_intent(
    task: AgentTeamTask, sha: str, title: str, body: str
) -> None:
    async with database.async_session() as db:
        proof = await db.get(AgentCloudPublication, task.id, with_for_update=True)
        if (
            proof is None
            or proof.generation != task.resume_count
            or proof.operation_id != task.billing_operation_id
            or proof.commit_sha != sha.lower()
            or cloud_publication_marker(task) not in body
        ):
            raise RuntimeError("Cloud Draft PR lacks matching reference evidence")
        proof.pr_title = title[:500]
        proof.pr_body = body
        await db.commit()


def _inspect_remote_publication(
    task: AgentTeamTask, proof: AgentCloudPublication
) -> tuple[bool, PRCreationResult | None]:
    """Check provider state; do not adopt another task's branch or PR."""
    github = GitHubAppClient()
    client = github.get_repo_client(task.repo_owner, task.repo_name)
    app_slug, _ = github.get_app_identity()
    if not client or not app_slug:
        raise RuntimeError("GitHub App identity is unavailable")
    repo = client.get_repo(task.repo_full_name)
    repository = repo.full_name.casefold()
    if repository != task.repo_full_name.casefold():
        return False, None
    if proof.candidate_pr_number:
        pr = repo.get_pull(proof.candidate_pr_number)
        published = (
            pr.state == "open"
            and pr.base.repo.full_name.casefold() == repository
            and pr.head.repo.full_name.casefold() == repository
            and pr.head.ref == task.pr_head_branch
            and pr.head.sha.lower() == proof.commit_sha
        )
        return published, (
            PRCreationResult(
                pr.number, pr.html_url, proof.commit_sha, pr.head.ref, proof.commit_sha
            )
            if published
            else None
        )
    try:
        ref = repo.get_git_ref(f"heads/{task.branch_name}")
    except GithubException as exc:
        if exc.status == 404:
            return False, None
        raise
    if ref.object.sha.lower() != proof.commit_sha:
        return False, None

    pulls = repo.get_pulls(
        state="all", head=f"{task.repo_owner}:{task.branch_name}", base=task.base_branch
    )
    expected_author = f"{app_slug.removesuffix('[bot]')}[bot]".casefold()
    marker = cloud_publication_marker(task)
    for pr in pulls:
        if (
            pr.head.repo.full_name.casefold() == repository
            and pr.base.repo.full_name.casefold() == repository
            and pr.head.ref == task.branch_name
            and pr.base.ref == task.base_branch
        ):
            if (
                pr.head.sha.lower() == proof.commit_sha
                and pr.user.login.casefold() == expected_author
                and marker in (pr.body or "")
            ):
                return True, PRCreationResult(
                    pr.number,
                    pr.html_url,
                    proof.commit_sha,
                    task.branch_name,
                    proof.commit_sha,
                )
            # A different existing PR controls this ref. Do not open a replacement.
            return False, None
    return True, None


async def reconcile_cloud_publications() -> None:
    """Recover prepared acknowledgements with bounded GitHub reads and fenced writes."""
    from backend.services.agent_team.cloud_tasks import require_cloud_task_scope

    now = now_utc()
    async with database.async_session() as db:
        ids = (
            (
                await db.execute(
                    select(AgentCloudPublication.task_id)
                    .join(
                        AgentTeamTask, AgentTeamTask.id == AgentCloudPublication.task_id
                    )
                    .where(
                        AgentCloudPublication.reconciliation_attempts < _ATTEMPTS,
                        AgentCloudPublication.reconcile_after <= now,
                        AgentTeamTask.status == "failed",
                        AgentTeamTask.failed_phase == "publication_unknown",
                        AgentTeamTask.resume_count == AgentCloudPublication.generation,
                        AgentTeamTask.billing_operation_id
                        == AgentCloudPublication.operation_id,
                    )
                    .order_by(AgentCloudPublication.reconcile_after)
                    .limit(4)
                )
            )
            .scalars()
            .all()
        )
    for task_id in ids:
        async with database.async_session() as db:
            proof = await db.get(AgentCloudPublication, task_id)
            task = await db.get(AgentTeamTask, task_id)
            if (
                proof is None
                or task is None
                or await has_live_service_execution_ownership(db, proof.operation_id)
            ):
                continue
            token = str(uuid4())
            generation = proof.generation
            operation_id = proof.operation_id
            changed = await db.execute(
                update(AgentCloudPublication)
                .where(
                    AgentCloudPublication.task_id == task_id,
                    AgentCloudPublication.generation == generation,
                    AgentCloudPublication.reconciliation_attempts < _ATTEMPTS,
                    AgentCloudPublication.reconcile_after <= now,
                )
                .values(
                    reconcile_token=token,
                    reconciliation_attempts=AgentCloudPublication.reconciliation_attempts
                    + 1,
                    reconcile_after=now + timedelta(seconds=_CLAIM_SECONDS),
                )
            )
            await db.commit()
            if changed.rowcount != 1:
                continue
        try:
            await require_cloud_task_scope(task, for_reconciliation=True)
            branch_proven, pr = await asyncio.to_thread(
                _inspect_remote_publication, task, proof
            )
            if branch_proven and pr is None and not proof.candidate_pr_number:
                from backend.workers.agent_team_worker import get_worker

                # The immutable published commit is already visible. The
                # same head/base pair and intent marker prevent a second PR.
                pr_service = AgentTeamPRService()
                title = proof.pr_title or sanitize_text(task.title)[:200]
                body = proof.pr_body
                if not body:
                    body = finalize_cloud_pr_body(
                        task,
                        pr_service.build_pr_body(
                            task_title=title,
                            task_summary=sanitize_text(task.summary or ""),
                            fullstack_analysis="",
                            fullstack_plan="",
                            review_summary="",
                            iteration_count=task.iteration_count or 0,
                            source_type=task.source_type,
                        ),
                    )
                await require_cloud_task_scope(task, for_reconciliation=True)
                await get_worker()._require_control_capability(
                    task.id, "github", ("github.write",)
                )
                pr = await pr_service.create_pull_request(
                    task.repo_owner,
                    task.repo_name,
                    title,
                    body,
                    task.branch_name,
                    task.base_branch,
                    draft=True,
                    expected_head_sha=proof.commit_sha,
                )
            if pr is not None:
                async with database.async_session() as db:
                    current = await db.get(AgentTeamTask, task_id, with_for_update=True)
                    current_proof = await db.get(
                        AgentCloudPublication, task_id, with_for_update=True
                    )
                    if (
                        current is not None
                        and current_proof is not None
                        and current_proof.reconcile_token == token
                        and current.resume_count == generation
                        and current.billing_operation_id == operation_id
                        and current.status == "failed"
                        and current.failed_phase == "publication_unknown"
                    ):
                        if current_proof.candidate_pr_number:
                            current.status = AgentTeamTaskStatus.WAITING_CI.value
                            current.current_phase = "waiting_ci"
                        else:
                            current.status = AgentTeamTaskStatus.COMPLETED.value
                            current.current_phase = "completed"
                            current.completed_at = now_utc()
                        current.error_message = current.failed_phase = None
                        current.pr_number, current.pr_url = pr.pr_number, pr.pr_url
                        current.pr_head_sha = proof.commit_sha
                        await db.commit()
        except Exception:
            logger.exception(
                "Cloud GitHub publication reconciliation failed", task_id=task_id
            )
