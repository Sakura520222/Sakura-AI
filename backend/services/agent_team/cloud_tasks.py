"""Admission and durable dispatch for user-authorized repository tasks."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID, uuid4

from github import GithubException
from loguru import logger
from pydantic import TypeAdapter
from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from backend.core.config import get_dynamic_config_fresh
from backend.core.github_app import GitHubAppClient
from backend.core.time_service import now_utc
from backend.models import database
from backend.models.agent_team_models import (
    AgentCloudCIRepair,
    AgentCloudPublication,
    AgentCloudSubmission,
    AgentTeamSession,
    AgentTeamSourceType,
    AgentTeamTask,
    AgentTeamTaskStatus,
)
from backend.models.billing_models import BillingOperation
from backend.models.telegram_models import TelegramUser
from backend.models.webhook_execution_models import WebhookExecutionReceipt
from backend.services.agent_team.codex_cloud import (
    CloudCodexRequest,
    CloudCodexRuntime,
    CloudCodexSelection,
)
from backend.services.agent_team.manual_dispatch import stage_manual_agent_dispatch
from backend.services.agent_team.pi_workspace_approval import CloudPiRequest
from backend.services.agent_team.submission_context import build_issue_context_markdown
from backend.services.billing_service import BillingError, BillingService
from backend.services.database_reset_runtime_service import (
    create_registered_background_task,
)
from backend.services.github_user_authorization_service import (
    GitHubUserAuthorizationService,
)
from backend.services.platform_runtime import get_platform_runtime
from backend.services.runtime_catalog import CatalogError
from backend.services.service_execution_capacity import (
    has_live_service_execution_ownership,
)

_REPOSITORY = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,98}/[A-Za-z0-9_.-]{1,100}")
_COMMIT = re.compile(r"[a-f0-9]{40}")
_DISPATCH_WINDOW = timedelta(minutes=5)
_DISPATCH_BATCH = 64
_RUNNING = frozenset({"queued", "cloning", "editing", "validating", "pushing"})
_PAUSABLE = _RUNNING - {"pushing"}
CLOUD_RESTART_RECOVERY_PHASE = "worker_restart_recovery"
MAX_CLOUD_RESTARTS = 3
CloudRuntimeRequest = CloudPiRequest | CloudCodexRequest
_RUNTIME_SELECTION = TypeAdapter(CloudPiRequest | CloudCodexSelection)


def load_cloud_runtime(
    snapshot: str | None,
) -> CloudPiRequest | CloudCodexSelection | None:
    return _RUNTIME_SELECTION.validate_json(snapshot) if snapshot is not None else None


class CloudTaskError(RuntimeError):
    def __init__(self, status: int, code: str):
        super().__init__(code)
        self.status = status
        self.code = code


@dataclass(frozen=True)
class CloudSource:
    repo_full_name: str
    base_branch: str
    base_sha: str
    reference_context: str


async def _require_repository_write(
    db: AsyncSession, actor: TelegramUser, repo_full_name: str
) -> None:
    if not actor.is_active or not actor.github_username:
        raise CloudTaskError(403, "cloud_task_github_identity_required")
    raw = await get_dynamic_config_fresh("agent_team_repo_allowlist") or ""
    allowlist = {
        item.strip().casefold()
        for item in raw.replace("\n", ",").split(",")
        if item.strip()
    }
    repository = repo_full_name.casefold()
    if allowlist and repository not in allowlist:
        raise CloudTaskError(403, "cloud_task_repository_denied")
    if repository.split("/", 1)[0] == actor.github_username.casefold():
        return
    authorization = await GitHubUserAuthorizationService().get_installations(
        db, actor.id, expected_github_username=actor.github_username
    )
    if authorization.status == "error":
        raise CloudTaskError(503, "cloud_task_github_unavailable")
    if authorization.status != "connected" or not any(
        repo.get("full_name", "").casefold() == repository
        and repo.get("can_push") is True
        for installation in authorization.installations
        for repo in installation.repositories
    ):
        raise CloudTaskError(403, "cloud_task_repository_denied")


def _valid_branch(value: str) -> bool:
    return (
        bool(re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_./-]{0,254}", value))
        and ".." not in value
        and value != "HEAD"
        and not value.endswith(".")
        and all(
            part and not part.startswith(".") and not part.endswith(".lock")
            for part in value.split("/")
        )
    )


def _load_source(
    repo_full_name: str, branch: str | None, issue_number: int | None
) -> CloudSource:
    owner, name = repo_full_name.split("/", 1)
    try:
        client = GitHubAppClient().get_repo_client(owner, name)
        if client is None:
            raise CloudTaskError(403, "cloud_task_app_install_required")
        repo = client.get_repo(repo_full_name)
        if repo.full_name.casefold() != repo_full_name.casefold() or repo.archived:
            raise CloudTaskError(403, "cloud_task_repository_denied")
        branch = branch or repo.default_branch
        if not _valid_branch(branch):
            raise CloudTaskError(422, "cloud_task_invalid_branch")
        branch_ref = repo.get_branch(branch)
        sha = branch_ref.commit.sha.lower()
        if branch != branch_ref.name or not _COMMIT.fullmatch(sha):
            raise CloudTaskError(422, "cloud_task_invalid_branch")
        context = ""
        if issue_number is not None:
            issue = repo.get_issue(issue_number)
            if issue.pull_request is not None or issue.state != "open":
                raise CloudTaskError(422, "cloud_task_open_issue_required")
            comments = []
            for index, comment in enumerate(issue.get_comments()):
                if index >= 20:
                    break
                comments.append(
                    {
                        "author": comment.user.login,
                        "body": (comment.body or "")[:2000],
                    }
                )
            context = build_issue_context_markdown(
                repo_full_name=repo.full_name,
                issue_number=issue_number,
                issue_analysis_context={},
                issue_comments=comments,
                issue_body=f"{issue.title}\n\n{(issue.body or '')[:12000]}",
            )
        return CloudSource(repo.full_name, branch, sha, context)
    except GithubException as exc:
        if exc.status == 404:
            raise CloudTaskError(404, "cloud_task_source_missing") from exc
        raise CloudTaskError(503, "cloud_task_github_unavailable") from exc


async def _existing_submission(db, request_key, intent_digest, actor_id):
    existing = await db.get(AgentCloudSubmission, request_key)
    if existing is None:
        return None
    if existing.actor_user_id != actor_id or existing.intent_digest != intent_digest:
        raise CloudTaskError(409, "cloud_task_request_conflict")
    return existing.task_id


async def read_owned_cloud_task(
    db: AsyncSession,
    *,
    task_id: int,
    actor_id: int,
    username: str,
    repository: str,
    evidence: bool = False,
) -> dict:
    """Project a task after its caller has reauthorized the selected repository."""
    if not username or not _REPOSITORY.fullmatch(repository):
        raise CloudTaskError(404, "cloud_task_not_found")
    task = (
        await db.execute(
            select(
                AgentTeamTask.id,
                AgentTeamTask.status,
                AgentTeamTask.current_phase,
                AgentTeamTask.pr_number,
                AgentTeamTask.pr_url,
                AgentTeamTask.pr_head_sha,
                AgentTeamTask.base_commit_sha,
                AgentTeamTask.resume_count,
                AgentTeamTask.billing_operation_id,
            )
            .join(
                AgentCloudSubmission, AgentCloudSubmission.task_id == AgentTeamTask.id
            )
            .join(TelegramUser, TelegramUser.id == AgentCloudSubmission.actor_user_id)
            .where(
                AgentTeamTask.id == task_id,
                AgentTeamTask.source_type == AgentTeamSourceType.CLOUD.value,
                func.lower(AgentTeamTask.repo_full_name) == repository.casefold(),
                func.lower(AgentTeamTask.started_by) == username.casefold(),
                TelegramUser.id == actor_id,
                TelegramUser.is_active.is_(True),
                func.lower(TelegramUser.github_username) == username.casefold(),
            )
        )
    ).one_or_none()
    if task is None:
        raise CloudTaskError(404, "cloud_task_not_found")
    canonical_pr = (
        f"https://github.com/{repository}/pull/{task.pr_number}"
        if task.pr_number and task.pr_number > 0
        else None
    )
    pr_url = (
        canonical_pr
        if canonical_pr and (task.pr_url or "").casefold() == canonical_pr.casefold()
        else None
    )
    if not evidence:
        return {
            "id": task.id,
            "status": task.status,
            "phase": task.current_phase,
            "pr_url": pr_url,
        }

    artifacts = []
    if (
        pr_url
        and task.billing_operation_id
        and task.status in {"pr_opened", "completed", "waiting_ci", "waiting_human"}
        and task.pr_head_sha
        and _COMMIT.fullmatch(task.pr_head_sha)
        and task.pr_head_sha != task.base_commit_sha
    ):
        proof = (
            await db.execute(
                select(
                    AgentCloudPublication.commit_sha,
                    AgentCloudPublication.candidate_pr_number,
                ).where(
                    AgentCloudPublication.task_id == task.id,
                    AgentCloudPublication.generation == task.resume_count,
                    AgentCloudPublication.operation_id == task.billing_operation_id,
                    AgentCloudPublication.commit_sha == task.pr_head_sha,
                    or_(
                        AgentCloudPublication.candidate_pr_number.is_(None),
                        AgentCloudPublication.candidate_pr_number == task.pr_number,
                    ),
                )
            )
        ).one_or_none()
        if proof is not None:
            artifacts.append(
                {
                    "kind": "pull_request",
                    "publication": "updated"
                    if proof.candidate_pr_number
                    else "created_as_draft",
                    "pr_number": task.pr_number,
                    "pr_url": pr_url,
                    "published_commit_sha": proof.commit_sha,
                    "commit_url": f"https://github.com/{repository}/commit/{proof.commit_sha}",
                }
            )
    return {"id": task.id, "artifacts": artifacts}


async def create_cloud_task(
    db: AsyncSession,
    user: dict,
    *,
    request_id: UUID,
    repo_full_name: str,
    goal: str,
    base_branch: str | None = None,
    issue_number: int | None = None,
    runtime: CloudRuntimeRequest | None = None,
    codex_runtime: CloudCodexRuntime | None = None,
) -> int:
    """Persist the task, billing admission and dispatch handoff together."""
    from backend.services.agent_team.api_operations import (
        _check_and_consume_agent_quota,
    )

    repo_full_name = repo_full_name.strip()
    goal = goal.strip()
    base_branch = base_branch.strip() if base_branch else None
    if (
        not _REPOSITORY.fullmatch(repo_full_name)
        or repo_full_name.split("/", 1)[1] in (".", "..")
        or not goal
    ):
        raise CloudTaskError(422, "cloud_task_invalid_input")
    if base_branch and not _valid_branch(base_branch):
        raise CloudTaskError(422, "cloud_task_invalid_branch")

    actor_id = int(user["user_id"])
    request_key = hashlib.sha256(f"{actor_id}:{request_id}".encode()).hexdigest()
    intent = (repo_full_name.casefold(), base_branch, issue_number, goal)
    if runtime is not None:
        intent += (runtime.model_dump(mode="json"),)
    digest = hashlib.sha256(json.dumps(intent).encode()).hexdigest()
    existing = await _existing_submission(db, request_key, digest, actor_id)
    if existing is not None:
        return existing
    actor = await db.get(TelegramUser, actor_id)
    if actor is None:
        raise CloudTaskError(403, "cloud_task_github_identity_required")
    await _require_repository_write(db, actor, repo_full_name)
    username = actor.github_username
    admin = actor.role in {"admin", "super_admin"}
    source = await asyncio.to_thread(
        _load_source, repo_full_name, base_branch, issue_number
    )
    repo_owner, repo_name = source.repo_full_name.split("/", 1)
    task = AgentTeamTask(
        source_type=AgentTeamSourceType.CLOUD.value,
        repo_full_name=source.repo_full_name,
        repo_owner=repo_owner,
        repo_name=repo_name,
        source_issue_number=issue_number,
        base_branch=source.base_branch,
        base_commit_sha=source.base_sha,
        title=next(line.strip() for line in goal.splitlines() if line.strip())[:200],
        summary=goal,
        started_by=username,
        status=AgentTeamTaskStatus.QUEUED.value,
        billing_user_id=None if admin else actor_id,
        billing_platform_reason="administrator_agent_task" if admin else None,
    )
    try:
        if isinstance(runtime, CloudPiRequest):
            if not get_platform_runtime().available():
                raise CloudTaskError(409, "cloud_task_pi_unavailable")
            task.ai_config_snapshot = runtime.model_dump_json()
        elif runtime is not None:
            if codex_runtime is None:
                raise CloudTaskError(409, "cloud_task_codex_unavailable")
            try:
                selection = await codex_runtime.admit(db, runtime)
            except CatalogError as exc:
                code = (
                    exc.code
                    if exc.code.startswith("cloud_task_codex_")
                    else "cloud_task_codex_unavailable"
                )
                raise CloudTaskError(exc.status, code) from exc
            task.ai_config_snapshot = selection.model_dump_json()
        db.add(task)
        await db.flush()
        db.add(
            AgentCloudSubmission(
                request_key=request_key,
                intent_digest=digest,
                task_id=task.id,
                actor_user_id=actor_id,
                reference_context=source.reference_context,
            )
        )
        await db.flush()  # Deduplicate before taking wallet and admission locks.
        ok, _ = await _check_and_consume_agent_quota(
            db,
            {"user_id": actor_id, "sub": username, "role": actor.role},
            operation_id=task.billing_operation_id,
            repo_name=task.repo_full_name,
            task_id=task.id,
        )
        if not ok:
            raise CloudTaskError(429, "cloud_task_quota_exhausted")
        await stage_manual_agent_dispatch(db, task)
        task_id = task.id
        await db.commit()
        return task_id
    except IntegrityError:
        await db.rollback()
        existing = await _existing_submission(db, request_key, digest, actor_id)
        if existing is not None:
            return existing
        raise
    except BaseException:
        await db.rollback()
        raise


async def require_cloud_task_scope(
    task: AgentTeamTask, *, before_publication=False, for_reconciliation=False
) -> str:
    """Recheck current actor and repository access before running or publishing."""
    async with database.async_session() as db:
        submission = await db.scalar(
            select(AgentCloudSubmission).where(AgentCloudSubmission.task_id == task.id)
        )
        current = await db.get(AgentTeamTask, task.id)
        if (
            submission is None
            or current is None
            or current.billing_operation_id != task.billing_operation_id
            or current.resume_count != task.resume_count
            or (
                (
                    current.status != "failed"
                    or current.failed_phase != "publication_unknown"
                )
                if for_reconciliation
                else current.status not in _RUNNING
            )
            or (before_publication and current.status != "pushing")
        ):
            raise CloudTaskError(409, "cloud_task_scope_changed")
        actor = await db.get(TelegramUser, submission.actor_user_id)
        if (
            actor is None
            or not actor.github_username
            or actor.github_username.casefold() != (task.started_by or "").casefold()
        ):
            raise CloudTaskError(403, "cloud_task_github_identity_required")
        context = submission.reference_context
        await _require_repository_write(db, actor, task.repo_full_name)
        return context


async def watch_cloud_task_control(
    task: AgentTeamTask, cancel_event: asyncio.Event
) -> None:
    """Propagate a committed pause/cancel across API and execution processes."""
    while not cancel_event.is_set():
        await asyncio.sleep(3)
        try:
            async with database.async_session() as db:
                current = await db.get(AgentTeamTask, task.id)
                if (
                    current is None
                    or current.billing_operation_id != task.billing_operation_id
                    or current.resume_count != task.resume_count
                    or current.status not in _RUNNING
                ):
                    cancel_event.set()
        except Exception:
            cancel_event.set()
            logger.exception("Cloud task control check failed")


async def pause_cloud_task(db: AsyncSession, task_id: int, user: dict) -> None:
    from backend.services.agent_team.api_operations import _can_access_task
    from backend.workers.agent_team_worker import request_task_cancel

    task = await db.get(
        AgentTeamTask, task_id, with_for_update=True, populate_existing=True
    )
    if task is None or task.source_type != AgentTeamSourceType.CLOUD.value:
        raise CloudTaskError(404, "cloud_task_not_found")
    if not _can_access_task(user, task):
        raise CloudTaskError(403, "cloud_task_repository_denied")
    if task.status not in _PAUSABLE:
        raise CloudTaskError(409, "cloud_task_cannot_pause")
    operation_id = task.billing_operation_id
    was_queued = task.status == "queued"
    task.status = AgentTeamTaskStatus.PAUSED.value
    task.current_phase = "paused"
    await db.commit()
    request_task_cancel(task_id, create=False)
    if was_queued:
        await _finish_interrupted_operation(operation_id, "cancelled")


async def continue_cloud_task(
    db: AsyncSession, task: AgentTeamTask, user: dict, *, restart: bool = False
) -> None:
    """Continue a settled operation with a new dispatch receipt."""
    from backend.services.agent_team.api_operations import (
        _check_and_consume_agent_quota,
    )

    validation_blocked = (
        not restart
        and task.status == "waiting_human"
        and task.failed_phase == "validating"
    )
    if (
        not validation_blocked and task.status not in {"paused", "failed", "cancelled"}
    ) or task.failed_phase == "publication_unknown":
        raise CloudTaskError(409, "cloud_task_cannot_continue")
    if task.pr_number and (
        restart
        or await db.scalar(
            select(AgentCloudCIRepair.task_id).where(
                AgentCloudCIRepair.task_id == task.id
            )
        )
        is None
    ):
        raise CloudTaskError(409, "cloud_task_cannot_continue")
    op = (
        await db.get(BillingOperation, task.billing_operation_id)
        if task.billing_operation_id
        else None
    )
    if op is not None and (
        op.outcome is None
        or await has_live_service_execution_ownership(db, op.operation_id)
    ):
        raise CloudTaskError(409, "cloud_task_attempt_still_stopping")
    if not await db.scalar(
        select(AgentCloudSubmission.task_id).where(
            AgentCloudSubmission.task_id == task.id
        )
    ):
        raise CloudTaskError(409, "cloud_task_scope_changed")
    resume_validation = False
    if not restart and task.ai_config_snapshot:
        from backend.services.agent_team.cloud_publication import (
            load_native_validation_checkpoint,
        )

        resume_validation = (
            await load_native_validation_checkpoint(db, task) is not None
        )
    if validation_blocked and not resume_validation:
        raise CloudTaskError(409, "cloud_task_cannot_continue")
    has_checkpoint = resume_validation or (
        not restart
        and bool(task.workspace_path and task.branch_name)
        and await db.scalar(
            select(AgentTeamSession.id)
            .where(
                AgentTeamSession.task_id == task.id,
                AgentTeamSession.role_name.notin_(("subagent", "harness_control")),
            )
            .limit(1)
        )
        is not None
    )
    use_previous_admission = bool(op is not None and not restart)
    if resume_validation and not use_previous_admission:
        raise CloudTaskError(409, "cloud_task_cannot_continue")
    task.status = AgentTeamTaskStatus.QUEUED.value
    task.current_phase = (
        "resuming_validation"
        if resume_validation
        else "resuming"
        if has_checkpoint
        else None
    )
    task.resume_count = (task.resume_count or 0) + 1
    task.error_message = None
    task.failed_phase = None
    task.completed_at = None
    if not use_previous_admission:
        task.billing_operation_id = str(uuid4())
    # Preserve the recorded payer even when an administrator continues it.
    if task.billing_user_id is not None:
        payer = await db.get(TelegramUser, task.billing_user_id)
        if payer is None or not payer.is_active:
            raise CloudTaskError(403, "cloud_task_github_identity_required")
        if int(user["user_id"]) != payer.id:
            raise CloudTaskError(403, "cloud_task_continue_by_initiator")
        if not use_previous_admission:
            ok, _ = await _check_and_consume_agent_quota(
                db,
                {"user_id": payer.id, "sub": payer.github_username, "role": "user"},
                operation_id=task.billing_operation_id,
                repo_name=task.repo_full_name,
                task_id=task.id,
            )
            if not ok:
                raise CloudTaskError(429, "cloud_task_quota_exhausted")
    if use_previous_admission:
        try:
            await BillingService(db).resume_operation(task.billing_operation_id)
        except BillingError as exc:
            raise CloudTaskError(409, "cloud_task_billing_pending") from exc
    await stage_manual_agent_dispatch(db, task, resume=has_checkpoint)
    await db.commit()


async def _finish_interrupted_operation(operation_id: str | None, status: str) -> None:
    if operation_id is None:
        return
    try:
        async with database.async_session() as db:
            operation = await db.get(BillingOperation, operation_id)
            if operation is not None and operation.outcome is None:
                await BillingService(db).finish_operation(operation_id, status)
                await db.commit()
    except Exception:
        # Existing billing reservation reconciliation can recover this
        # independently of the committed task transition.
        logger.exception("Cloud task interrupted operation reconciliation failed")


async def recover_cloud_dispatch_candidates(db, *, now):
    """Fence pre-start crashes with the receipt and select one bounded batch."""
    candidates = (
        await db.execute(
            select(WebhookExecutionReceipt.receipt_id, AgentTeamTask.id)
            .join(
                AgentTeamTask,
                WebhookExecutionReceipt.operation_id
                == AgentTeamTask.billing_operation_id,
            )
            .where(
                AgentTeamTask.source_type == AgentTeamSourceType.CLOUD.value,
                WebhookExecutionReceipt.feature == "agent",
                func.coalesce(
                    WebhookExecutionReceipt.source["cloud_generation"].as_integer(), 0
                )
                == AgentTeamTask.resume_count,
                (
                    (
                        (WebhookExecutionReceipt.status == "retryable")
                        & (AgentTeamTask.status == "queued")
                    )
                    | (
                        WebhookExecutionReceipt.status.in_(
                            ("pending_reconciliation", "processing")
                        )
                        & (WebhookExecutionReceipt.updated_at < now - _DISPATCH_WINDOW)
                        & AgentTeamTask.status.in_(_RUNNING | {"paused", "cancelled"})
                    )
                ),
            )
            .order_by(
                WebhookExecutionReceipt.created_at, WebhookExecutionReceipt.receipt_id
            )
            .limit(_DISPATCH_BATCH)
        )
    ).all()
    result = []
    interrupted = []
    for receipt_id, task_id in candidates:
        receipt = await db.get(
            WebhookExecutionReceipt,
            receipt_id,
            with_for_update=True,
            populate_existing=True,
        )
        if receipt is None or receipt.source.get("origin") != "webui":
            continue
        if receipt.source.get("task_id") != task_id:
            continue
        task = await db.get(
            AgentTeamTask, task_id, with_for_update=True, populate_existing=True
        )
        if (
            task is None
            or task.billing_operation_id != receipt.operation_id
            or task.resume_count != receipt.source.get("cloud_generation", 0)
        ):
            continue
        if (
            receipt.status in ("pending_reconciliation", "processing")
            and receipt.updated_at < now - _DISPATCH_WINDOW
        ):
            # The worker sets 'processing' under the same receipt lock before
            # any side effect. An old claim is fenced by the next claim's token.
            if await has_live_service_execution_ownership(
                db, receipt.operation_id, for_update=True
            ):
                continue
            safe_handoff = (
                receipt.status == "pending_reconciliation" and task.status == "queued"
            )
            changed = await db.execute(
                update(WebhookExecutionReceipt)
                .where(
                    WebhookExecutionReceipt.receipt_id == receipt_id,
                    WebhookExecutionReceipt.status == receipt.status,
                    WebhookExecutionReceipt.owner_token == receipt.owner_token,
                )
                .values(status="retryable" if safe_handoff else "accepted")
            )
            if changed.rowcount != 1:
                continue
            if safe_handoff:
                result.append((receipt_id, task_id))
            else:
                if task.status in _RUNNING:
                    if (
                        task.status != "pushing"
                        and task.resume_count < MAX_CLOUD_RESTARTS
                    ):
                        task.status = AgentTeamTaskStatus.PAUSED.value
                        task.current_phase = CLOUD_RESTART_RECOVERY_PHASE
                    else:
                        phase = (
                            "publication_unknown"
                            if task.status == "pushing"
                            else "worker_interrupted"
                        )
                        task.status = AgentTeamTaskStatus.FAILED.value
                        task.current_phase = task.failed_phase = phase
                        task.error_message = phase
                        task.completed_at = now
                interrupted.append(
                    (
                        receipt.operation_id,
                        "cancelled"
                        if task.status in {"paused", "cancelled"}
                        else "failed",
                    )
                )
            continue
        if receipt.status == "retryable" and task.status == "queued":
            result.append((receipt_id, task_id))
    await db.commit()
    return result, interrupted


async def resume_interrupted_cloud_tasks() -> None:
    """Resume only crash-paused work after its previous billing attempt settled."""
    async with database.async_session() as db:
        ids = (
            (
                await db.execute(
                    select(AgentTeamTask.id)
                    .join(
                        BillingOperation,
                        BillingOperation.operation_id
                        == AgentTeamTask.billing_operation_id,
                    )
                    .where(
                        AgentTeamTask.source_type == AgentTeamSourceType.CLOUD.value,
                        AgentTeamTask.status == "paused",
                        AgentTeamTask.current_phase == CLOUD_RESTART_RECOVERY_PHASE,
                        BillingOperation.outcome.is_not(None),
                    )
                    .order_by(AgentTeamTask.updated_at, AgentTeamTask.id)
                    .limit(8)
                )
            )
            .scalars()
            .all()
        )
    for task_id in ids:
        async with database.async_session() as db:
            task = await db.get(
                AgentTeamTask, task_id, with_for_update=True, populate_existing=True
            )
            if (
                task is None
                or task.status != "paused"
                or task.current_phase != CLOUD_RESTART_RECOVERY_PHASE
            ):
                continue
            owner_id = await db.scalar(
                select(AgentCloudSubmission.actor_user_id).where(
                    AgentCloudSubmission.task_id == task.id
                )
            )
            owner = (
                await db.get(TelegramUser, owner_id) if owner_id is not None else None
            )
            if (
                owner is None
                or not owner.is_active
                or (owner.github_username or "").casefold()
                != (task.started_by or "").casefold()
                or task.resume_count >= MAX_CLOUD_RESTARTS
            ):
                task.status = "failed"
                task.current_phase = task.failed_phase = "worker_interrupted"
                task.error_message = "Cloud task restart needs human intervention"
                task.completed_at = now_utc()
                await db.commit()
                continue
            try:
                await continue_cloud_task(db, task, {"user_id": owner.id})
            except CloudTaskError as exc:
                await db.rollback()
                if exc.code not in {
                    "cloud_task_attempt_still_stopping",
                    "cloud_task_billing_pending",
                }:
                    logger.warning(
                        "Cloud restart admission denied: task_id={}, code={}",
                        task_id,
                        exc.code,
                    )


async def run_cloud_task_dispatcher() -> None:
    """Wake after commits and recover safe pending handoffs after restart."""
    from backend.services.agent_team.api_operations import _run_agent_task_background
    from backend.services.agent_team.cloud_ci_discovery import (
        discover_missed_cloud_ci_failures,
    )
    from backend.services.agent_team.cloud_ci_repair import (
        admit_pending_ci_repairs,
        reconcile_cloud_ci_outcomes,
    )
    from backend.services.agent_team.cloud_publication import (
        reconcile_cloud_publications,
    )

    create_registered_background_task(
        _run_cloud_maintenance(reconcile_cloud_publications, 15),
        "agent.cloud_reconcile",
    )
    create_registered_background_task(
        _run_cloud_maintenance(admit_pending_ci_repairs, 30),
        "agent.cloud_ci_admission",
    )
    create_registered_background_task(
        _run_cloud_maintenance(discover_missed_cloud_ci_failures, 60),
        "agent.cloud_ci_discovery",
    )
    create_registered_background_task(
        _run_cloud_maintenance(reconcile_cloud_ci_outcomes, 30),
        "agent.cloud_ci_outcomes",
    )
    active = {}
    while True:
        try:
            async with database.async_session() as db:
                batch, interrupted = await recover_cloud_dispatch_candidates(
                    db, now=now_utc()
                )
            for operation_id, status in interrupted:
                await _finish_interrupted_operation(operation_id, status)
            for receipt_id, task_id in batch:
                if receipt_id in active:
                    continue
                worker = create_registered_background_task(
                    _run_agent_task_background(task_id, receipt_id),
                    "agent.cloud_execution",
                )
                active[receipt_id] = worker
                worker.add_done_callback(
                    lambda _, key=receipt_id: active.pop(key, None)
                )
            await resume_interrupted_cloud_tasks()
            if len(batch) == _DISPATCH_BATCH:
                # Allow workers to claim their rows before scanning another page.
                await asyncio.sleep(1)
                continue
        except Exception:
            logger.exception("Cloud task dispatch batch failed")
        await asyncio.sleep(5)


async def _run_cloud_maintenance(job, interval):
    while True:
        try:
            await job()
        except Exception:
            logger.exception("Cloud maintenance batch failed: {}", job.__name__)
        await asyncio.sleep(interval)
