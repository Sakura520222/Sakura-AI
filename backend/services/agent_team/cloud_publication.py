"""Fence and reconcile the exact GitHub write prepared by a cloud attempt."""

from __future__ import annotations

import asyncio
import re
from datetime import timedelta
from typing import TYPE_CHECKING
from uuid import uuid4

from github import GithubException
from loguru import logger
from sqlalchemy import select, update

from backend.core.github_app import GitHubAppClient
from backend.core.log_sanitizer import sanitize_text
from backend.core.time_service import now_utc
from backend.models import database
from backend.models.agent_team_models import (
    AgentCloudPublication,
    AgentTeamTask,
    AgentTeamTaskStatus,
)
from backend.services.agent_team.conversation_checkpoint import (
    ConversationCheckpointService,
    RuntimeBindingConflict,
)
from backend.services.agent_team.execution import TrustedGitRunner
from backend.services.agent_team.harness_runtime import create_harness_runtime
from backend.services.agent_team.lifecycle_hooks import HookFailure
from backend.services.agent_team.pr_service import AgentTeamPRService, PRCreationResult
from backend.services.agent_team.tool_scheduler import workspace_barrier
from backend.services.agent_team.tools.base import ToolContext
from backend.services.service_execution_capacity import (
    has_live_service_execution_ownership,
)

if TYPE_CHECKING:
    from backend.services.agent_team.pr_service import _ApiCommitChange

_ATTEMPTS = 3
_CLAIM_SECONDS = 180


def cloud_publication_marker(task: AgentTeamTask) -> str:
    return f"<!-- sakura-cloud-task:{task.id}:{task.resume_count or 0} -->"


async def verify_native_workspace_before_publication(
    task: AgentTeamTask,
    publisher: AgentTeamPRService,
    context: ToolContext,
    modified_files: list[str],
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


async def record_cloud_reference_intent(task: AgentTeamTask, sha: str) -> None:
    from backend.services.agent_team.cloud_tasks import require_cloud_task_scope

    await require_cloud_task_scope(task, before_publication=True)
    if not re.fullmatch(r"[a-f0-9]{40}", sha.lower()):
        raise RuntimeError("Invalid cloud publication commit")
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
                title = proof.pr_title or sanitize_text(task.title)[:200]
                body = proof.pr_body or (
                    "The inspected commit was recovered after an interrupted publication. "
                    "See the task's Activity for implementation and test evidence."
                    + (
                        f"\n\nRefs #{task.source_issue_number}"
                        if task.source_issue_number
                        else ""
                    )
                    + f"\n\n{cloud_publication_marker(task)}"
                )
                await require_cloud_task_scope(task, for_reconciliation=True)
                await get_worker()._require_control_capability(
                    task.id, "github", ("github.write",)
                )
                pr = await AgentTeamPRService().create_pull_request(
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
