"""Find recent failures of explicitly enrolled GitHub Actions workflows."""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import islice, zip_longest

from github import GithubException
from loguru import logger
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from backend.core.redis import get_async_redis
from backend.core.time_service import now_utc
from backend.models import database
from backend.models.agent_team_models import AgentCloudCIRepair
from backend.models.database import CIFailure
from backend.services.agent_team.cloud_ci_repair import (
    CIRepairRule,
    CIWorkflowObservation,
    _authorized_administrator,
    _latest_workflow_run,
    _load_policy,
    _positive_id,
    _repair_pr_matches_policy,
    _repair_repository,
)
from backend.services.agent_team.cloud_tasks import _COMMIT, CloudTaskError

_REPOSITORY_INTERVAL_SECONDS = 15 * 60
_REPOSITORIES_PER_TICK = 4
_OPEN_PULLS_PER_BASE = 4
_HEADS_PER_REPOSITORY = 6
_FAILURE_AGE = timedelta(hours=1)


@dataclass(frozen=True, slots=True)
class _RepairHead:
    pr_number: int
    branch: str
    sha: str


@dataclass(frozen=True, slots=True)
class _ObservedFailure:
    head: _RepairHead
    check_name: str
    conclusion: str
    external_id: str
    updated_at: datetime
    identity: CIWorkflowObservation


def _eligible_heads(repository: str, rule: CIRepairRule):
    recovery = rule.recovery
    if recovery is None:
        return None, ()
    repo = _repair_repository(repository, installation_id=recovery.installation_id)
    if repo is None or not _positive_id(repo.id):
        return None, ()
    # Interleave recent PRs from the configured bases. A busy base should not
    # consume the entire read budget before the other bases get a candidate.
    pages = [
        islice(
            repo.get_pulls(state="open", sort="updated", direction="desc", base=base),
            _OPEN_PULLS_PER_BASE,
        )
        for base in rule.base_branches
    ]
    candidates = (
        _RepairHead(pr.number, pr.head.ref, pr.head.sha.lower())
        for group in zip_longest(*pages)
        for pr in group
        if pr is not None
        and _positive_id(pr.number)
        and pr.number <= 2**31 - 1
        and _repair_pr_matches_policy(repo, pr, rule)
        and pr.head.repo.id == repo.id
        and pr.base.repo.id == repo.id
        and _COMMIT.fullmatch(pr.head.sha.lower())
    )
    return repo, tuple(islice(candidates, _HEADS_PER_REPOSITORY))


def _probe_workflows(repo, heads, rule: CIRepairRule, observed_at: datetime):
    recovery = rule.recovery
    if recovery is None:
        return ()
    failures = []
    for head in heads:
        for name, workflow_id in recovery.workflows.items():
            run = _latest_workflow_run(
                repo, workflow_id, head.sha, head_branch=head.branch
            )
            if (
                run is None
                or run.name != name
                or run.status != "completed"
                or run.conclusion not in {"failure", "timed_out"}
                or not _positive_id(run.run_attempt)
                or not isinstance(run.updated_at, datetime)
                or run.updated_at.utcoffset() is None
                or not observed_at - _FAILURE_AGE <= run.updated_at <= observed_at
            ):
                continue
            failures.append(
                _ObservedFailure(
                    head=head,
                    check_name=name,
                    conclusion=run.conclusion,
                    external_id=f"{run.id}:{run.run_attempt}",
                    updated_at=run.updated_at,
                    identity=CIWorkflowObservation(
                        installation_id=recovery.installation_id,
                        repository_id=repo.id,
                        workflow_id=workflow_id,
                        observed_at=observed_at,
                    ),
                )
            )
            break  # The repair lane accepts only one failure per PR.
    return tuple(failures)


async def _exclude_admitted(repository: str, heads: tuple[_RepairHead, ...]):
    async with database.async_session() as db:
        admitted = set(
            (
                await db.execute(
                    select(AgentCloudCIRepair.pr_number).where(
                        AgentCloudCIRepair.repository_key == repository,
                        AgentCloudCIRepair.pr_number.in_(
                            [head.pr_number for head in heads]
                        ),
                        AgentCloudCIRepair.status == "admitted",
                    )
                )
            ).scalars()
        )
    return tuple(head for head in heads if head.pr_number not in admitted)


async def _stage_observation(repo_full_name: str, failure: _ObservedFailure) -> bool:
    owner, repo = repo_full_name.split("/", 1)
    saved = select(CIFailure.id).where(
        CIFailure.repo_full_name == repo_full_name,
        CIFailure.head_sha == failure.head.sha,
        CIFailure.source == "workflow_run",
        CIFailure.external_id == failure.external_id,
    )
    async with database.async_session() as db:
        if await db.scalar(saved) is not None:
            return False
        db.add(
            CIFailure(
                repo_owner=owner,
                repo_name=repo,
                repo_full_name=repo_full_name,
                pr_number=failure.head.pr_number,
                head_sha=failure.head.sha,
                source="workflow_run",
                name=failure.check_name,
                conclusion=failure.conclusion,
                external_id=failure.external_id,
                webhook_observed=False,
                api_observation_json=failure.identity.model_dump_json(),
                created_at=failure.updated_at,
            )
        )
        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()
            if await db.scalar(saved) is None:
                raise
            return False
    return True


async def discover_missed_cloud_ci_failures() -> None:
    """Stage observations for the normal, independently verifying admission worker."""
    enrolled = {
        repo: rule
        for repo, rule in (await _load_policy()).items()
        if rule.recovery is not None
    }
    if not enrolled:
        return
    redis = await get_async_redis()
    claimed = 0
    for repository, rule in enrolled.items():
        if claimed == _REPOSITORIES_PER_TICK:
            break
        key = hashlib.sha256(repository.encode()).hexdigest()
        # This lease only limits the read rate across replicas. The database
        # owns failure identity and admission even if Redis loses the key.
        if not await redis.set(
            f"sakura:agent:cloud:ci-discovery:{key}",
            "1",
            ex=_REPOSITORY_INTERVAL_SECONDS,
            nx=True,
        ):
            continue
        claimed += 1
        try:
            await _authorized_administrator(rule, repository)
            repo, heads = await asyncio.to_thread(_eligible_heads, repository, rule)
            if not heads:
                continue
            heads = await _exclude_admitted(repository, heads)
            if not heads:
                continue
            failures = await asyncio.to_thread(
                _probe_workflows, repo, heads, rule, now_utc()
            )
            if not failures:
                continue
            current = (await _load_policy()).get(repository)
            if current != rule:
                continue
            for failure in failures:
                if await _stage_observation(repo.full_name, failure):
                    logger.info(
                        "Observed a Cloud CI failure via the GitHub API",
                        pr_number=failure.head.pr_number,
                        installation_id=failure.identity.installation_id,
                        workflow_id=failure.identity.workflow_id,
                    )
        except (CloudTaskError, GithubException) as error:
            logger.warning(
                "Cloud CI discovery could not read a configured repository",
                repository=repository,
                http_status=error.status,
            )
        except Exception:
            logger.exception("Cloud CI discovery failed", repository=repository)
