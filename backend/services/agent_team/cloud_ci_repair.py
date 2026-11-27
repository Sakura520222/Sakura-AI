"""Admit one policy-authorized repair of a current, failing GitHub PR head."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from dataclasses import dataclass
from datetime import timedelta
from itertools import islice
from pathlib import PurePosixPath
from uuid import uuid4

from github import GithubException
from loguru import logger
from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)
from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.exc import IntegrityError

from backend.core.config import get_dynamic_config_fresh
from backend.core.github_app import GitHubAppClient
from backend.core.log_sanitizer import sanitize_text
from backend.core.time_service import now_utc
from backend.models import database
from backend.models.agent_team_models import (
    AgentCloudCIRepair,
    AgentCloudPublication,
    AgentCloudSubmission,
    AgentTeamTask,
)
from backend.models.database import CIFailure
from backend.models.telegram_models import TelegramUser
from backend.services.agent_team.cloud_tasks import (
    _COMMIT,
    _REPOSITORY,
    CloudTaskError,
    _require_repository_write,
    _valid_branch,
)
from backend.services.agent_team.conversation_checkpoint import (
    ConversationCheckpointService,
)
from backend.services.agent_team.execution import (
    ExecutionProfile,
    ExecutionRequest,
    TrustedGitRunner,
    execution_workspace_key,
)
from backend.services.agent_team.manual_dispatch import stage_manual_agent_dispatch

_FAILURE_EVENTS = ("check_run", "check_suite", "workflow_job", "workflow_run", "status")
_FOLLOWUP_GRACE = timedelta(minutes=5)
_FOLLOWUP_DEADLINE = timedelta(hours=24)
_FOLLOWUP_LEASE = timedelta(minutes=2)
_FOLLOWUP_SCAN_LIMIT = 100
_FOLLOWUP_CONCLUSIONS = {"success", "failure", "timed_out"}


def _positive_id(value) -> bool:
    return type(value) is int and 0 < value <= 2**63 - 1


@dataclass(frozen=True)
class CISignal:
    name: str
    sha: str
    event_id: int
    conclusion: str
    attempt: int | None


def _parse_ci_signal(event: str, payload: dict) -> CISignal | None:
    if event == "status":
        item = payload
        sha, name = item.get("sha"), item.get("context")
        conclusion = item.get("state")
        if conclusion == "error":
            conclusion = "failure"
    else:
        if payload.get("action") != "completed":
            return None
        item = payload.get(event)
        if not isinstance(item, dict):
            return None
        sha, conclusion = item.get("head_sha"), item.get("conclusion")
        name = item.get("name")
        if event == "check_suite":
            app = item.get("app")
            if not isinstance(app, dict) or not app.get("slug"):
                return None
            name = f"suite:{app['slug']}"
        elif event == "workflow_run":
            repository = payload.get("repository")
            origin = item.get("repository")
            head_repository = item.get("head_repository")
            branch = item.get("head_branch")
            if (
                not isinstance(repository, dict)
                or not _positive_id(repository.get("id"))
                or not isinstance(origin, dict)
                or not isinstance(head_repository, dict)
                or origin.get("id") != repository["id"]
                or head_repository.get("id") != repository["id"]
                or not isinstance(branch, str)
                or not 0 < len(branch) <= 255
                or not _positive_id(item.get("workflow_id"))
            ):
                return None
    identifier = item.get("id")
    attempt = (
        item.get("run_attempt") if event in {"workflow_run", "workflow_job"} else None
    )
    if (
        conclusion not in _FOLLOWUP_CONCLUSIONS
        or not isinstance(name, str)
        or not name
        or len(name) > 255
        or not isinstance(sha, str)
        or not _COMMIT.fullmatch(sha)
        or not _positive_id(identifier)
        or (event == "workflow_run" and not _positive_id(attempt))
    ):
        return None
    return CISignal(
        name, sha, identifier, conclusion, attempt if _positive_id(attempt) else None
    )


async def record_cloud_ci_signal(event: str, payload: dict) -> bool:
    """Stage these additional GitHub event types after webhook signature verification."""
    from backend.api.webhook import resolve_pr_number_for_ci
    from backend.services.ci_failure_service import CIFailureService

    repository = payload.get("repository") or {}
    full_name = repository.get("full_name") or ""
    if not isinstance(full_name, str) or not _REPOSITORY.fullmatch(full_name):
        return False
    rule = (await _load_policy()).get(full_name.casefold())
    if rule is None:
        return False
    signal = _parse_ci_signal(event, payload)
    if (
        signal is None
        or signal.conclusion == "success"
        or signal.name not in rule.checks
    ):
        return False
    item = payload if event == "status" else payload[event]
    owner, repo = full_name.split("/", 1)
    if event == "workflow_run":
        configured_id = (
            rule.recovery.workflows.get(signal.name) if rule.recovery else None
        )
        if configured_id is not None and item["workflow_id"] != configured_id:
            return False
        pull = await asyncio.to_thread(
            _workflow_run_pr_number,
            full_name,
            repository["id"],
            item["head_branch"],
            signal.sha,
            rule,
        )
    else:
        pull = await resolve_pr_number_for_ci(
            owner, repo, full_name, signal.sha, item.get("pull_requests", [])
        )
    if not _positive_id(pull) or pull > 2**31 - 1:
        return False
    external_id = str(signal.event_id)
    if event == "workflow_run":
        external_id += f":{signal.attempt}"
    try:
        await CIFailureService()._upsert_failure(
            repo_owner=owner,
            repo_name=repo,
            repo_full_name=full_name,
            pr_number=pull,
            head_sha=signal.sha,
            source=event,
            name=signal.name,
            conclusion=signal.conclusion,
            external_id=external_id,
            output_title=None,
            output_summary=sanitize_text(str(item.get("description") or ""))[:2000]
            or None,
            output_text=None,
            annotations=None,
            annotations_total=0,
            failed_steps=None,
            details_url=None,
        )
    except IntegrityError:
        # Another delivery may win the existing CIFailure unique identity.
        async with database.async_session() as db:
            existing = await db.scalar(
                select(CIFailure)
                .where(
                    CIFailure.repo_full_name == full_name,
                    CIFailure.head_sha == signal.sha,
                    CIFailure.source == event,
                    CIFailure.external_id == external_id,
                )
                .with_for_update()
            )
            if existing is None:
                raise
            if (
                existing.pr_number == pull
                and existing.name == signal.name
                and existing.conclusion == signal.conclusion
            ):
                existing.webhook_observed = True
                await db.commit()
    return True


class CIRecoveryPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    installation_id: int = Field(gt=0, le=2**63 - 1)
    workflows: dict[str, int] = Field(min_length=1, max_length=3)

    @field_validator("workflows")
    @classmethod
    def validate_workflow_ids(cls, values: dict[str, int]) -> dict[str, int]:
        if not all(_positive_id(identifier) for identifier in values.values()):
            raise ValueError("Invalid GitHub workflow ID")
        if len(set(values.values())) != len(values):
            raise ValueError("A recovery workflow ID may only be configured once")
        return values


class CIWorkflowObservation(BaseModel):
    """Provenance for a read from the GitHub App's authenticated REST API."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    installation_id: int = Field(gt=0, le=2**63 - 1)
    repository_id: int = Field(gt=0, le=2**63 - 1)
    workflow_id: int = Field(gt=0, le=2**63 - 1)
    observed_at: AwareDatetime


class CIRepairRule(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    administrator: str = Field(min_length=1, max_length=100)
    base_branches: list[str] = Field(min_length=1, max_length=12)
    head_prefixes: list[str] = Field(min_length=1, max_length=12)
    checks: list[str] = Field(min_length=1, max_length=30)
    allowed_paths: list[str] = Field(min_length=1, max_length=40)
    test_argv: list[str] = Field(min_length=1, max_length=24)
    test_timeout_seconds: int = Field(default=300, ge=10, le=900)
    recovery: CIRecoveryPolicy | None = None

    @model_validator(mode="after")
    def validate_recovery_checks(self):
        if self.recovery is not None and not self.recovery.workflows.keys() <= set(
            self.checks
        ):
            raise ValueError("Recovery workflows must be recognized repair checks")
        return self

    @field_validator("base_branches")
    @classmethod
    def validate_branches(cls, values):
        if not all(_valid_branch(ref) for ref in values):
            raise ValueError("Invalid CI repair base branch")
        return values

    @field_validator("head_prefixes")
    @classmethod
    def validate_prefixes(cls, values):
        if not all(
            prefix.endswith("/") and _valid_branch(prefix + "head") for prefix in values
        ):
            raise ValueError("CI repair head prefixes must end with a slash")
        return values

    @field_validator("allowed_paths")
    @classmethod
    def validate_paths(cls, values):
        if not all(_safe_change_path(path.rstrip("/")) for path in values):
            raise ValueError("Invalid CI repair path")
        return values

    @field_validator("test_argv", "checks")
    @classmethod
    def validate_strings(cls, values):
        if not all(
            text.strip() and len(text) <= 500 and not any(ord(c) < 32 for c in text)
            for text in values
        ):
            raise ValueError("Invalid CI rule text")
        return values

    def digest(self) -> str:
        # Discovery configuration authorizes a read source. The existing write
        # authorization binds the repository's repair policy independently.
        return hashlib.sha256(
            self.model_dump_json(exclude={"recovery"}).encode()
        ).hexdigest()

    def matches_digest(self, admitted: str | None) -> bool:
        return admitted == self.digest()


def _safe_change_path(value: str) -> bool:
    parts = value.split("/")
    return bool(
        value
        and len(value) <= 500
        and "\\" not in value
        and not any(part in ("", ".", "..") for part in parts)
        and parts[0].casefold() not in {".git", ".github", ".gitmodules", ".sakura"}
        and all(ord(char) >= 32 for char in value)
    )


def parse_ci_repair_policy(raw: str) -> dict[str, CIRepairRule]:
    policies = json.loads(raw)
    if not isinstance(policies, dict) or len(policies) > 30:
        raise ValueError("CI policy must be a repository map")
    result = {}
    for name, config in policies.items():
        if not _REPOSITORY.fullmatch(name) or name.casefold() in result:
            raise ValueError("Invalid or duplicate CI policy repository")
        result[name.casefold()] = CIRepairRule.model_validate(config)
    return result


async def _load_policy() -> dict[str, CIRepairRule]:
    try:
        return parse_ci_repair_policy(
            await get_dynamic_config_fresh("agent_team_ci_repair_policy") or "{}"
        )
    except ValueError:
        return {}  # Invalid legacy/edited policy grants no authorization.


@dataclass(frozen=True)
class VerifiedFailure:
    repo_name: str
    head_sha: str
    head_branch: str
    base_branch: str
    pr_url: str
    event_type: str
    external_id: int
    run_id: int
    run_attempt: int | None
    producer_key: str | None = None


class PendingGitHubFailure(RuntimeError):
    """The provider run has not yet reached the required terminal state."""


def _repair_repository(repo_full_name: str, *, installation_id: int | None = None):
    owner, name = repo_full_name.split("/", 1)
    github = GitHubAppClient()
    client = (
        github.get_repo_client(owner, name)
        if installation_id is None
        else github.get_repo_client(
            owner, name, expected_installation_id=installation_id
        )
    )
    if client is None:
        raise RuntimeError("Repository installation is unavailable")
    repo = client.get_repo(repo_full_name)
    return (
        repo
        if repo.full_name.casefold() == repo_full_name.casefold() and not repo.archived
        else None
    )


def _repair_pr_matches_policy(repo, pr, rule: CIRepairRule) -> bool:
    canonical = repo.full_name.casefold()
    return bool(
        pr.state == "open"
        and pr.head.repo is not None
        and pr.base.repo.full_name.casefold() == canonical
        and pr.head.repo.full_name.casefold() == canonical
        and pr.head.ref not in {repo.default_branch, pr.base.ref}
        and pr.base.ref in rule.base_branches
        and pr.head.ref.startswith(tuple(rule.head_prefixes))
    )


def _workflow_run_pr_number(
    repo_full_name: str,
    repository_id: int,
    head_branch: str,
    head_sha: str,
    rule: CIRepairRule,
) -> int | None:
    if not head_branch.startswith(tuple(rule.head_prefixes)):
        return None
    repo = _repair_repository(repo_full_name)
    if repo is None or repo.id != repository_id:
        return None
    owner, _ = repo.full_name.split("/", 1)
    pulls = list(
        islice(
            repo.get_pulls(state="open", head=f"{owner}:{head_branch}"),
            _FOLLOWUP_SCAN_LIMIT + 1,
        )
    )
    if len(pulls) > _FOLLOWUP_SCAN_LIMIT:
        return None
    matches = [
        pr.number
        for pr in pulls
        if _repair_pr_matches_policy(repo, pr, rule)
        and pr.head.repo.id == pr.base.repo.id == repo.id
        and pr.head.ref == head_branch
        and pr.head.sha == head_sha
    ]
    return matches[0] if len(matches) == 1 else None


def _current_repair_pr(
    repo_full_name: str,
    pr_number: int,
    head_sha: str,
    rule: CIRepairRule,
    *,
    observation: CIWorkflowObservation | None = None,
):
    repo = _repair_repository(
        repo_full_name,
        installation_id=observation.installation_id if observation else None,
    )
    if repo is None or (
        observation is not None and repo.id != observation.repository_id
    ):
        return None
    pr = repo.get_pull(pr_number)
    if not _repair_pr_matches_policy(repo, pr, rule) or pr.head.sha.lower() != head_sha:
        return None
    if observation is not None and (
        pr.head.repo.id != repo.id or pr.base.repo.id != repo.id
    ):
        return None
    return repo, pr


def _authorized_workflow_observation(
    row: CIFailure, rule: CIRepairRule
) -> CIWorkflowObservation | None:
    if (
        row.source != "workflow_run"
        or rule.recovery is None
        or not row.api_observation_json
        or len(row.api_observation_json) > 1024
    ):
        return None
    try:
        evidence = CIWorkflowObservation.model_validate_json(row.api_observation_json)
    except ValidationError:
        return None
    if (
        evidence.installation_id != rule.recovery.installation_id
        or rule.recovery.workflows.get(row.name) != evidence.workflow_id
    ):
        return None
    return evidence


def _verify_failure(
    row: CIFailure, rule: CIRepairRule, *, successful: bool = False
) -> VerifiedFailure | None:
    identifier, _, signed_attempt = (row.external_id or "").partition(":")
    conclusions = {"success"} if successful else {"failure", "timed_out"}
    if (
        row.conclusion not in conclusions
        or row.name not in rule.checks
        or not _COMMIT.fullmatch(row.head_sha)
        or not identifier.isdecimal()
        or len(identifier) > 18
        or (row.source == "workflow_run") != bool(signed_attempt)
    ):
        return None
    observation = None
    if row.webhook_observed is False:
        observation = _authorized_workflow_observation(row, rule)
        if observation is None:
            return None
    resolved = _current_repair_pr(
        row.repo_full_name, row.pr_number, row.head_sha, rule, observation=observation
    )
    if resolved is None:
        return None
    repo, pr = resolved
    external_id = int(identifier)
    run_attempt = None
    if row.source == "workflow_job":
        job = repo.get_workflow_job(external_id)
        run = repo.get_workflow_run(job.run_id)
        if run.status != "completed":
            raise PendingGitHubFailure()
        if (
            job.head_sha != row.head_sha
            or job.name != row.name
            or job.status != "completed"
            or job.conclusion not in conclusions
            or run.head_sha != row.head_sha
            or run.run_attempt != job.run_attempt
            or run.conclusion not in conclusions
        ):
            return None
        run_id = job.run_id
        run_attempt = job.run_attempt
        producer = f"workflow:{run.workflow_id}"
    elif row.source == "check_run":
        check = repo.get_check_run(external_id)
        if (
            check.head_sha != row.head_sha
            or check.name != row.name
            or check.status != "completed"
            or check.conclusion not in conclusions
        ):
            return None
        latest = repo.get_commit(row.head_sha).get_check_runs(
            check_name=row.name, filter="latest"
        )
        newest = next(
            (item for item in islice(latest, 100) if item.app.id == check.app.id), None
        )
        if newest is None or newest.id != external_id:
            return None
        run_id = check.check_suite_id
        producer = f"app:{check.app.id}"
    elif row.source == "workflow_run":
        run = repo.get_workflow_run(external_id)
        configured_id = rule.recovery.workflows.get(row.name) if rule.recovery else None
        if (
            not signed_attempt.isdecimal()
            or run.id != external_id
            or not _positive_id(run.workflow_id)
            or not _positive_id(run.run_attempt)
            or (configured_id is not None and run.workflow_id != configured_id)
            or run.name != row.name
            or run.head_sha != row.head_sha
            or run.head_branch != pr.head.ref
            or pr.head.repo.id != repo.id
            or pr.base.repo.id != repo.id
            or not _workflow_run_is_same_repository(repo, run)
        ):
            return None
        expected_attempt = int(signed_attempt)
        if run.run_attempt > expected_attempt:
            return None
        if run.run_attempt < expected_attempt or run.status != "completed":
            raise PendingGitHubFailure()
        if run.conclusion != row.conclusion:
            return None
        latest = _latest_workflow_run(
            repo, run.workflow_id, row.head_sha, head_branch=pr.head.ref
        )
        if latest is None or latest.id < external_id:
            raise PendingGitHubFailure()
        if latest.id != external_id or not _positive_id(latest.run_attempt):
            return None
        if latest.run_attempt > expected_attempt:
            return None
        if latest.run_attempt < expected_attempt or latest.status != "completed":
            raise PendingGitHubFailure()
        run_id, run_attempt = run.id, run.run_attempt
        producer = f"workflow:{run.workflow_id}"
    elif row.source == "check_suite":
        suite = repo.get_check_suite(external_id)
        if (
            suite.head_sha != row.head_sha
            or f"suite:{suite.app.slug}" != row.name
            or suite.status != "completed"
            or suite.conclusion not in conclusions
        ):
            return None
        latest = repo.get_commit(row.head_sha).get_check_suites(app_id=suite.app.id)
        suite_ids = [item.id for item in islice(latest, 101)]
        if len(suite_ids) > 100 or max(suite_ids, default=None) != external_id:
            return None
        run_id = suite.id
        producer = f"app:{suite.app.id}"
    elif row.source == "status":
        statuses = repo.get_commit(row.head_sha).get_statuses()
        latest = next(
            (item for item in islice(statuses, 100) if item.context == row.name), None
        )
        if (
            latest is None
            or latest.id != external_id
            or latest.state not in ({"success"} if successful else {"failure", "error"})
        ):
            return None
        run_id = latest.id
        creator = getattr(latest, "creator", None)
        if creator is None:
            return None
        producer = f"status:{creator.id}"
    else:
        return None
    return VerifiedFailure(
        repo.full_name,
        row.head_sha,
        pr.head.ref,
        pr.base.ref,
        pr.html_url,
        row.source,
        external_id,
        run_id,
        run_attempt,
        producer,
    )


def _workflow_run_is_same_repository(repo, run) -> bool:
    return (
        getattr(getattr(run, "repository", None), "id", None) == repo.id
        and getattr(getattr(run, "head_repository", None), "id", None) == repo.id
    )


def _latest_workflow_run(repo, workflow_id: int, head_sha: str, *, head_branch: str):
    runs = repo.get_workflow(workflow_id).get_runs(
        branch=head_branch, head_sha=head_sha
    )
    bounded = list(islice(runs, _FOLLOWUP_SCAN_LIMIT + 1))
    if len(bounded) > _FOLLOWUP_SCAN_LIMIT:
        return None
    return max(
        (
            run
            for run in bounded
            if run.workflow_id == workflow_id
            and run.head_sha == head_sha
            and _positive_id(run.id)
            and run.head_branch == head_branch
            and _workflow_run_is_same_repository(repo, run)
        ),
        key=lambda run: run.id,
        default=None,
    )


def _discover_followup(
    task: AgentTeamTask, repair: AgentCloudCIRepair, rule: CIRepairRule
) -> CISignal | None:
    """Resolve an omitted webhook from the frozen producer and active PR head."""
    source = repair.event_type
    producer = re.fullmatch(
        r"(app|workflow|status):([1-9][0-9]{0,17})", repair.producer_key or ""
    )
    if (
        producer is None
        or repair.check_name not in rule.checks
        or not task.pr_head_sha
        or not _COMMIT.fullmatch(task.pr_head_sha)
    ):
        return None
    kind, raw_id = producer.groups()
    producer_id = int(raw_id)
    resolved = _current_repair_pr(
        task.repo_full_name, repair.pr_number, task.pr_head_sha, rule
    )
    if resolved is None:
        return None
    repo, pr = resolved
    attempt = None
    if kind == "status" and source == "status":
        statuses = repo.get_commit(task.pr_head_sha).get_statuses()
        result = next(
            (
                item
                for item in islice(statuses, _FOLLOWUP_SCAN_LIMIT)
                if item.context == repair.check_name
            ),
            None,
        )
        if (
            result is None
            or getattr(getattr(result, "creator", None), "id", None) != producer_id
        ):
            return None
        conclusion = "failure" if result.state == "error" else result.state
    else:
        if kind == "app" and source == "check_run":
            checks = repo.get_commit(task.pr_head_sha).get_check_runs(
                check_name=repair.check_name, filter="latest"
            )
            result = next(
                (
                    item
                    for item in islice(checks, _FOLLOWUP_SCAN_LIMIT)
                    if getattr(getattr(item, "app", None), "id", None) == producer_id
                ),
                None,
            )
            if result is None or result.name != repair.check_name:
                return None
        elif kind == "app" and source == "check_suite":
            suites = repo.get_commit(task.pr_head_sha).get_check_suites(
                app_id=producer_id
            )
            bounded = list(islice(suites, _FOLLOWUP_SCAN_LIMIT + 1))
            if len(bounded) > _FOLLOWUP_SCAN_LIMIT:
                return None
            result = max(bounded, key=lambda item: item.id, default=None)
            if (
                result is None
                or result.app.id != producer_id
                or f"suite:{result.app.slug}" != repair.check_name
            ):
                return None
        elif kind == "workflow" and source in {"workflow_run", "workflow_job"}:
            run = _latest_workflow_run(
                repo, producer_id, task.pr_head_sha, head_branch=pr.head.ref
            )
            if (
                run is None
                or run.status != "completed"
                or not _positive_id(run.run_attempt)
            ):
                return None
            attempt = run.run_attempt
            result = run
            if source == "workflow_job":
                jobs = list(
                    islice(run.jobs(_filter="latest"), _FOLLOWUP_SCAN_LIMIT + 1)
                )
                matching = [job for job in jobs if job.name == repair.check_name]
                if len(jobs) > _FOLLOWUP_SCAN_LIMIT or len(matching) != 1:
                    return None
                result = matching[0]
                if result.run_id != run.id or result.run_attempt != attempt:
                    return None
            if result.name != repair.check_name:
                return None
        else:
            return None
        if result.head_sha != task.pr_head_sha or result.status != "completed":
            return None
        conclusion = result.conclusion
    if conclusion not in _FOLLOWUP_CONCLUSIONS or not _positive_id(result.id):
        return None
    return CISignal(repair.check_name, task.pr_head_sha, result.id, conclusion, attempt)


def _verify_followup(
    task: AgentTeamTask, repair: AgentCloudCIRepair, rule: CIRepairRule
) -> CISignal | None:
    if repair.observed_conclusion is not None:
        observed = _verify_followup_signal(
            task,
            repair,
            rule,
            CISignal(
                repair.check_name,
                task.pr_head_sha,
                repair.observed_event_id,
                repair.observed_conclusion,
                repair.observed_run_attempt,
            ),
        )
        if observed is not None or repair.event_type != "workflow_run":
            return observed
    return _verify_followup_signal(
        task, repair, rule, _discover_followup(task, repair, rule)
    )


def _verify_followup_signal(
    task: AgentTeamTask,
    repair: AgentCloudCIRepair,
    rule: CIRepairRule,
    signal: CISignal | None,
) -> CISignal | None:
    if signal is None or not _positive_id(signal.event_id):
        return None
    identifier = str(signal.event_id)
    if repair.event_type == "workflow_run":
        identifier += f":{signal.attempt}"
    result = CIFailure(
        repo_owner=task.repo_owner,
        repo_name=task.repo_name,
        repo_full_name=task.repo_full_name,
        pr_number=repair.pr_number,
        head_sha=signal.sha,
        source=repair.event_type,
        name=signal.name,
        conclusion=signal.conclusion,
        external_id=identifier,
    )
    # Reuse the normal GitHub verifier, including a fresh PR-head check after
    # listing. A name shared by multiple producers never establishes identity.
    verified = _verify_failure(result, rule, successful=signal.conclusion == "success")
    if (
        verified is None
        or verified.producer_key != repair.producer_key
        or verified.head_branch != repair.head_branch
        or verified.base_branch != task.base_branch
        or (signal.attempt is not None and verified.run_attempt != signal.attempt)
    ):
        return None
    return signal


async def _claim_failure(row: CIFailure, now):
    key = (row.repo_full_name.casefold(), row.pr_number)
    token = str(uuid4())
    try:
        async with database.async_session() as db:
            receipt = await db.get(AgentCloudCIRepair, key, with_for_update=True)
            if receipt is None:
                receipt = AgentCloudCIRepair(
                    repository_key=key[0], pr_number=key[1], failure_id=row.id
                )
                db.add(receipt)
                await db.flush()
            if (
                receipt.status == "admitted"
                or receipt.failure_id > row.id
                or (receipt.failure_id == row.id and receipt.status == "rejected")
                or (receipt.status == "verifying" and receipt.next_attempt_at > now)
            ):
                return None
            # Rate-delay only this delivery, including across worker restarts.
            if (
                receipt.failure_id == row.id
                and receipt.attempts
                and receipt.next_attempt_at > now
            ):
                return None
            attempts = (
                (receipt.attempts or 0) + 1 if receipt.failure_id == row.id else 1
            )
            changed = await db.execute(
                update(AgentCloudCIRepair)
                .where(
                    AgentCloudCIRepair.repository_key == key[0],
                    AgentCloudCIRepair.pr_number == key[1],
                    AgentCloudCIRepair.failure_id == receipt.failure_id,
                    AgentCloudCIRepair.status == receipt.status,
                    AgentCloudCIRepair.attempts == (receipt.attempts or 0),
                )
                .values(
                    status="verifying",
                    failure_id=row.id,
                    claim_token=token,
                    attempts=attempts,
                    next_attempt_at=now + timedelta(minutes=3),
                )
            )
            await db.commit()
            return (key, token) if changed.rowcount == 1 else None
    except IntegrityError:
        return None


async def _authorized_administrator(
    rule: CIRepairRule, repo_name: str
) -> tuple[int, str]:
    async with database.async_session() as db:
        actor = await db.scalar(
            select(TelegramUser).where(
                func.lower(TelegramUser.github_username)
                == rule.administrator.casefold()
            )
        )
        if actor is None or actor.role not in {"admin", "super_admin"}:
            raise CloudTaskError(403, "ci_repair_administrator_required")
        actor_id, username = actor.id, actor.github_username
        await _require_repository_write(db, actor, repo_name)
        return actor_id, username


async def _resolve_claim(key, token, row, rule, verified, *, retry=False):
    actor = None
    if verified is not None:
        actor = await _authorized_administrator(rule, verified.repo_name)
        current_rule = (await _load_policy()).get(key[0])
        configured_id = (
            current_rule.recovery.workflows.get(row.name)
            if current_rule and current_rule.recovery and row.source == "workflow_run"
            else None
        )
        if (
            current_rule is None
            or current_rule.digest() != rule.digest()
            or (
                configured_id is not None
                and verified.producer_key != f"workflow:{configured_id}"
            )
            or (
                row.webhook_observed is False
                and _authorized_workflow_observation(row, current_rule) is None
            )
        ):
            verified = None
    async with database.async_session() as db:
        receipt = await db.get(AgentCloudCIRepair, key, with_for_update=True)
        if (
            receipt is None
            or receipt.claim_token != token
            or receipt.status != "verifying"
        ):
            return
        if verified is None:
            receipt.status = "pending" if retry and receipt.attempts < 5 else "rejected"
            receipt.next_attempt_at = now_utc() + timedelta(
                seconds=60 * receipt.attempts
            )
            await db.commit()
            return
        actor_id, username = actor
        owner, name = verified.repo_name.split("/", 1)
        task = AgentTeamTask(
            source_type="cloud",
            source_id=row.id,
            repo_full_name=verified.repo_name,
            repo_owner=owner,
            repo_name=name,
            title=f"Repair failing CI: {row.name}"[:250],
            summary=(
                "Repair the recorded failing check on this pull request with a minimal software change. "
                f"The only authorized write paths are {json.dumps(rule.allowed_paths)}. "
                f"Verify with this command argument list {json.dumps(rule.test_argv)}. "
                "Keep the test and all other files intact. Clear your generated workspace artifacts, inspect the "
                "scoped diff, and call finish_task immediately after verification succeeds. "
                "The worker will repeat the configured verification before publishing."
            ),
            status="queued",
            started_by=username,
            billing_platform_reason="authorized_ci_automation",
            pr_number=row.pr_number,
            pr_url=verified.pr_url,
            base_branch=verified.base_branch,
            base_commit_sha=verified.head_sha,
            pr_head_sha=verified.head_sha,
            pr_head_branch=verified.head_branch,
            pr_head_repo_full_name=verified.repo_name,
        )
        db.add(task)
        await db.flush()
        request_key = hashlib.sha256(f"ci:{key[0]}:{key[1]}".encode()).hexdigest()
        origin = (
            "GitHub API observation"
            if row.webhook_observed is False
            else "GitHub webhook"
        )
        evidence = sanitize_text(
            f"{origin}: {row.source} {row.name} {row.conclusion}\n"
            f"{row.output_summary or ''}\n{row.output_text or ''}\n"
            f"{row.failed_steps_json or ''}\n{row.annotations_json or ''}"
        )[:16000]
        db.add(
            AgentCloudSubmission(
                request_key=request_key,
                intent_digest=rule.digest(),
                task_id=task.id,
                actor_user_id=actor_id,
                reference_context=evidence,
            )
        )
        receipt.status = "admitted"
        receipt.task_id = task.id
        receipt.policy_digest = rule.digest()
        receipt.event_type = verified.event_type
        receipt.check_name = row.name
        receipt.external_id = verified.external_id
        receipt.head_sha = verified.head_sha
        receipt.head_branch = verified.head_branch
        receipt.run_id = verified.run_id
        receipt.run_attempt = verified.run_attempt
        receipt.producer_key = verified.producer_key
        await stage_manual_agent_dispatch(db, task)
        await db.commit()


async def admit_pending_ci_repairs():
    """Independently verify persisted webhook or API observations before admission."""
    policies = await _load_policy()
    if not policies:
        return
    now = now_utc()
    async with database.async_session() as db:
        rows = (
            (
                await db.execute(
                    select(CIFailure)
                    .outerjoin(
                        AgentCloudCIRepair,
                        (
                            AgentCloudCIRepair.repository_key
                            == func.lower(CIFailure.repo_full_name)
                        )
                        & (AgentCloudCIRepair.pr_number == CIFailure.pr_number),
                    )
                    .where(
                        func.lower(CIFailure.repo_full_name).in_(policies),
                        CIFailure.created_at >= now - timedelta(hours=1),
                        CIFailure.source.in_(_FAILURE_EVENTS),
                        or_(
                            AgentCloudCIRepair.repository_key.is_(None),
                            (AgentCloudCIRepair.status != "admitted")
                            & (AgentCloudCIRepair.next_attempt_at <= now)
                            & or_(
                                AgentCloudCIRepair.failure_id < CIFailure.id,
                                (AgentCloudCIRepair.failure_id == CIFailure.id)
                                & (AgentCloudCIRepair.status != "rejected"),
                            ),
                        ),
                    )
                    .order_by(CIFailure.id.desc())
                    .limit(8)
                )
            )
            .scalars()
            .all()
        )
    for row in rows:
        rule = policies[row.repo_full_name.casefold()]
        claimed = await _claim_failure(row, now)
        if claimed is None:
            continue
        key, token = claimed
        try:
            if row.webhook_observed is False:
                await _authorized_administrator(rule, row.repo_full_name)
            verified = await asyncio.to_thread(_verify_failure, row, rule)
            await _resolve_claim(key, token, row, rule, verified)
        except CloudTaskError as exc:
            await _resolve_claim(key, token, row, rule, None, retry=exc.status >= 500)
        except GithubException as exc:
            await _resolve_claim(key, token, row, rule, None, retry=exc.status != 404)
        except PendingGitHubFailure:
            await _resolve_claim(key, token, row, rule, None, retry=True)
        except Exception:
            logger.exception("Cloud CI repair admission failed", ci_failure_id=row.id)
            await _resolve_claim(key, token, row, rule, None, retry=True)


async def record_cloud_ci_outcome(event: str, payload: dict) -> None:
    """Keep a signed post-repair signal even if the ref write is still completing."""
    signal = _parse_ci_signal(event, payload)
    repository = (payload.get("repository") or {}).get("full_name")
    if signal is None or not isinstance(repository, str):
        return
    if repository.casefold() not in await _load_policy():
        return
    async with database.async_session() as db:
        rows = (
            (
                await db.execute(
                    select(AgentCloudCIRepair)
                    .join(AgentTeamTask, AgentTeamTask.id == AgentCloudCIRepair.task_id)
                    .join(
                        AgentCloudPublication,
                        AgentCloudPublication.task_id == AgentTeamTask.id,
                    )
                    .where(
                        AgentCloudCIRepair.repository_key == repository.casefold(),
                        AgentCloudCIRepair.status == "admitted",
                        AgentCloudCIRepair.event_type == event,
                        AgentCloudCIRepair.check_name == signal.name,
                        AgentCloudPublication.commit_sha == signal.sha,
                        AgentCloudPublication.operation_id
                        == AgentTeamTask.billing_operation_id,
                        AgentCloudPublication.generation == AgentTeamTask.resume_count,
                        AgentTeamTask.status.in_(("pushing", "waiting_ci", "failed")),
                    )
                    .with_for_update()
                )
            )
            .scalars()
            .all()
        )
        for repair in rows:
            if event == "workflow_run":
                run = payload["workflow_run"]
                if (
                    repair.head_branch != run["head_branch"]
                    or repair.producer_key != f"workflow:{run['workflow_id']}"
                ):
                    continue
            if (signal.event_id, signal.attempt or 0) <= (
                repair.observed_event_id or 0,
                repair.observed_run_attempt or 0,
            ):
                continue
            repair.observed_event_id = signal.event_id
            repair.observed_run_attempt = signal.attempt
            repair.observed_conclusion = signal.conclusion
            repair.outcome_check_attempts = 0
            repair.outcome_check_after = now_utc()
        await db.commit()


def _followup_publication_matches(
    proof: AgentCloudPublication | None, task: AgentTeamTask, pr_number: int
) -> bool:
    return (
        proof is not None
        and task.pr_number == pr_number == proof.candidate_pr_number
        and proof.commit_sha == task.pr_head_sha
        and proof.generation == task.resume_count
        and proof.operation_id == task.billing_operation_id
    )


async def _lock_followup(db, task_id, repository, pr_number):
    task = await db.get(
        AgentTeamTask, task_id, with_for_update=True, populate_existing=True
    )
    if task is None or task.status != "waiting_ci":
        return None
    repair = await db.get(
        AgentCloudCIRepair,
        (repository, pr_number),
        with_for_update=True,
        populate_existing=True,
    )
    if (
        repair is None
        or repair.status != "admitted"
        or repair.task_id != task_id
        or task.repo_full_name.casefold() != repository
        or not _followup_publication_matches(
            await db.get(AgentCloudPublication, task_id), task, pr_number
        )
    ):
        return None
    return task, repair


def _followup_identity(task: AgentTeamTask, repair: AgentCloudCIRepair) -> tuple:
    return (
        task.pr_head_sha,
        task.pr_head_branch,
        task.base_branch,
        task.billing_operation_id,
        task.resume_count,
        repair.policy_digest,
        repair.producer_key,
        repair.event_type,
        repair.check_name,
        repair.observed_event_id,
        repair.observed_run_attempt,
        repair.observed_conclusion,
        repair.outcome_check_after,
        repair.outcome_check_attempts,
    )


async def _claim_followup(task_id: int, repository: str, pr_number: int):
    async with database.async_session() as db:
        locked = await _lock_followup(db, task_id, repository, pr_number)
        if locked is None:
            return None
        task, repair = locked
        now = now_utc()
        due = repair.outcome_check_after or task.updated_at + _FOLLOWUP_GRACE
        if due > now:
            return None
        # Reuse the durable due-at value as a short read lease. A signed
        # observation can invalidate it while GitHub I/O runs outside the lock.
        repair.outcome_check_after = (now + _FOLLOWUP_LEASE).replace(microsecond=0)
        repair.outcome_check_attempts += 1
        await db.commit()
        return task, repair


async def reconcile_cloud_ci_outcomes() -> None:
    """Check signed observations promptly and recover missing ones on a bounded schedule."""
    now = now_utc()
    async with database.async_session() as db:
        rows = (
            await db.execute(
                select(
                    AgentTeamTask.id,
                    AgentCloudCIRepair.repository_key,
                    AgentCloudCIRepair.pr_number,
                )
                .join(AgentTeamTask, AgentTeamTask.id == AgentCloudCIRepair.task_id)
                .join(
                    AgentCloudPublication,
                    AgentCloudPublication.task_id == AgentTeamTask.id,
                )
                .where(
                    AgentTeamTask.status == "waiting_ci",
                    AgentCloudCIRepair.status == "admitted",
                    AgentCloudPublication.candidate_pr_number
                    == AgentTeamTask.pr_number,
                    AgentCloudPublication.commit_sha == AgentTeamTask.pr_head_sha,
                    AgentCloudPublication.generation == AgentTeamTask.resume_count,
                    AgentCloudPublication.operation_id
                    == AgentTeamTask.billing_operation_id,
                    or_(
                        AgentCloudCIRepair.outcome_check_after <= now,
                        and_(
                            AgentCloudCIRepair.outcome_check_after.is_(None),
                            AgentTeamTask.updated_at <= now - _FOLLOWUP_GRACE,
                        ),
                    ),
                )
                .order_by(AgentTeamTask.updated_at, AgentTeamTask.id)
                .limit(6)
            )
        ).all()
    if not rows:
        return
    policies = await _load_policy()
    for task_id, repository, pr_number in rows:
        claimed = await _claim_followup(task_id, repository, pr_number)
        if claimed is None:
            continue
        task, repair = claimed
        rule = policies.get(repository)
        has_observation = repair.observed_conclusion is not None
        eligible = rule is not None and rule.matches_digest(repair.policy_digest)
        transient = False
        verified = None
        if eligible:
            try:
                await _authorized_administrator(rule, task.repo_full_name)
                verified = await asyncio.to_thread(_verify_followup, task, repair, rule)
            except PendingGitHubFailure, GithubException:
                transient = True
            except CloudTaskError as exc:
                transient = exc.status >= 500
                eligible = transient
            except Exception:
                transient = True
                logger.exception(
                    "Cloud CI outcome verification failed", task_id=task.id
                )

        async with database.async_session() as db:
            locked = await _lock_followup(db, task_id, repository, pr_number)
            if locked is None:
                continue
            current, receipt = locked
            if _followup_identity(current, receipt) != _followup_identity(task, repair):
                continue

            checked_at = now_utc()
            deadline = current.updated_at + _FOLLOWUP_DEADLINE
            if verified is not None:
                receipt.observed_event_id = verified.event_id
                receipt.observed_run_attempt = verified.attempt
                receipt.observed_conclusion = verified.conclusion
                receipt.outcome_check_after = None
                if verified.conclusion == "success":
                    current.current_phase = "completed"
                    current.status = "completed"
                    current.completed_at = checked_at
                    current.error_message = current.failed_phase = None
                else:
                    current.status = "waiting_human"
                    current.current_phase = current.failed_phase = (
                        "ci_failed_after_repair"
                    )
                    current.error_message = (
                        "The configured GitHub check failed on the repair commit."
                    )
            elif has_observation and transient and receipt.outcome_check_attempts <= 4:
                receipt.outcome_check_after = checked_at + timedelta(minutes=2)
            elif (
                eligible
                and (not has_observation or receipt.event_type == "workflow_run")
                and checked_at < deadline
            ):
                # Signed webhooks bypass this delay. This is a sparse fallback
                # for published repairs, limited to their original producer.
                minutes = 15 * 2 ** min(receipt.outcome_check_attempts - 1, 5)
                receipt.outcome_check_after = min(
                    checked_at + timedelta(minutes=minutes), deadline
                )
            else:
                receipt.outcome_check_after = None
                current.status = "waiting_human"
                current.current_phase = current.failed_phase = "ci_followup_unconfirmed"
                current.error_message = "The repair commit was published, but the configured GitHub check could not be confirmed."
            await db.commit()
            if verified is not None and not has_observation:
                logger.info(
                    "Recovered missing Cloud CI outcome from GitHub",
                    task_id=task_id,
                    event_id=verified.event_id,
                    conclusion=verified.conclusion,
                )


async def load_ci_repair_rule(task: AgentTeamTask) -> CIRepairRule:
    """Recheck the exact provider failure and approved policy before acting."""
    async with database.async_session() as db:
        repair = await db.scalar(
            select(AgentCloudCIRepair).where(AgentCloudCIRepair.task_id == task.id)
        )
        source = (
            await db.get(CIFailure, repair.failure_id) if repair is not None else None
        )
    rule = (await _load_policy()).get(task.repo_full_name.casefold())
    if (
        repair is None
        or source is None
        or rule is None
        or not rule.matches_digest(repair.policy_digest)
        or task.pr_number != repair.pr_number
        or task.pr_head_sha != repair.head_sha
        or task.pr_head_branch != repair.head_branch
    ):
        raise CloudTaskError(409, "ci_repair_scope_revoked")
    _, username = await _authorized_administrator(rule, task.repo_full_name)
    if username.casefold() != (task.started_by or "").casefold():
        raise CloudTaskError(409, "ci_repair_scope_revoked")
    verified = await asyncio.to_thread(_verify_failure, source, rule)
    if verified is None or (
        verified.external_id != repair.external_id
        or verified.event_type != repair.event_type
        or verified.run_id != repair.run_id
        or verified.run_attempt != repair.run_attempt
        or verified.producer_key != repair.producer_key
        or verified.head_sha != repair.head_sha
        or verified.head_branch != repair.head_branch
        or verified.base_branch != task.base_branch
    ):
        raise CloudTaskError(409, "ci_repair_failure_superseded")
    return rule


def _validate_change_scope(rule: CIRepairRule, files: list[str]) -> None:
    for name in files:
        relative = PurePosixPath(name)
        if not _safe_change_path(name) or not any(
            relative == PurePosixPath(path.rstrip("/"))
            or path.endswith("/")
            and PurePosixPath(path) in relative.parents
            for path in rule.allowed_paths
        ):
            raise CloudTaskError(409, "ci_repair_path_denied")


async def run_ci_repair_verification(
    task, rule, workspace, workspace_service, runner, publisher, cancel_event
):
    git = TrustedGitRunner(workspace, workspace_service)
    before = await publisher._collect_changes_for_api_commit(git)
    if not before or any(change.mode == "120000" for change in before):
        raise CloudTaskError(409, "ci_repair_no_publishable_changes")
    _validate_change_scope(rule, [item.path for item in before])
    report = await runner.execute(
        ExecutionRequest(
            workspace_key=execution_workspace_key(workspace, workspace_service),
            argv=tuple(rule.test_argv),
            profile=ExecutionProfile.AGENT,
            timeout_seconds=rule.test_timeout_seconds,
            cancel_event=cancel_event,
        )
    )
    await ConversationCheckpointService(task.id).record_control_event(
        {
            "event": "ci_verification",
            "exit_code": report.exit_code,
            "timed_out": report.timed_out,
            "stdout": sanitize_text(report.stdout)[:3500],
            "stderr": sanitize_text(report.stderr)[:3500],
        }
    )
    if (
        report.exit_code != 0
        or report.cancelled
        or report.timed_out
        or report.infrastructure_error
    ):
        raise CloudTaskError(409, "ci_repair_verification_failed")
    if await publisher._collect_changes_for_api_commit(git) != before:
        raise CloudTaskError(409, "ci_repair_test_changed_worktree")
    return before
