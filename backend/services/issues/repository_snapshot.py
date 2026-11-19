"""Authorize and persist Issue code evidence before any local tool reads it."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path

from sqlalchemy.exc import IntegrityError

from backend.core.log_sanitizer import sensitive_log_scope
from backend.models import database
from backend.models.database import IssueRepositorySnapshot
from backend.services.agent_team.execution import TrustedGitRunner
from backend.services.agent_team.workspace_service import AgentTeamWorkspaceService
from backend.services.ai_reviewer.tools.pinned_repo_adapter import PinnedRepoAdapter

_REPOSITORY = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_COMMIT = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


class IssueSnapshotUnavailable(RuntimeError):
    """A fixed diagnostic used when the immutable evidence cannot be admitted."""


def issue_snapshot_execution_key(issue_info: dict, task_id: str) -> tuple[str, str]:
    if issue_info.get("delivery_id"):
        return ("delivery", str(issue_info["delivery_id"]))
    if issue_info.get("_reanalysis_analysis_id"):
        return ("reanalysis", str(issue_info["_reanalysis_analysis_id"]))
    return ("task", task_id)


def _source_key(
    repository_id: int, issue_number: int, execution_key: tuple[str, str]
) -> str:
    return hashlib.sha256(
        json.dumps(
            [repository_id, issue_number, execution_key],
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8"),
    ).hexdigest()


async def _pin(
    repo, repository_id: int, issue_number: int, execution_key: tuple[str, str]
) -> str:
    key = _source_key(repository_id, issue_number, execution_key)
    async with database.async_session() as db:
        existing = await db.get(IssueRepositorySnapshot, key)
        if existing is not None:
            return existing.commit_sha

    selected_branch = await asyncio.to_thread(repo.get_branch, repo.default_branch)
    commit = selected_branch.commit.sha
    if not isinstance(commit, str) or not _COMMIT.fullmatch(commit):
        raise IssueSnapshotUnavailable("Issue repository did not report a valid commit")

    async with database.async_session() as db:
        try:
            async with db.begin_nested():
                db.add(
                    IssueRepositorySnapshot(
                        source_key=key,
                        repository_id=repository_id,
                        commit_sha=commit,
                    )
                )
                await db.flush()
        except IntegrityError:
            existing = await db.get(
                IssueRepositorySnapshot,
                key,
                with_for_update=True,
                populate_existing=True,
            )
            if existing is None:
                raise
            return existing.commit_sha
        await db.commit()
        return commit


def _installation_token(github_app, owner: str, name: str) -> str:
    installation = github_app.integration.get_installation(owner=owner, repo=name)
    return github_app.integration.get_access_token(installation.id).token


async def _fetch_verified_commit(
    runner: TrustedGitRunner,
    remote: str,
    commit: str,
    token: str,
    *,
    fetch_ref: str | None = None,
    local_ref: str | None = None,
) -> None:
    """Fetch from the already authorized remote and verify the resulting object."""
    if not _COMMIT.fullmatch(commit) or not token:
        raise IssueSnapshotUnavailable("Repository commit admission is incomplete")
    ref = fetch_ref or commit
    fetch_args = ["git", "fetch", "--depth=1", "--no-tags"]
    if local_ref is not None:
        fetch_args.append("--no-write-fetch-head")
        ref = f"{ref}:{local_ref}"
    with sensitive_log_scope(token):
        fetched = await runner.run_args(
            [*fetch_args, remote, ref],
            timeout_seconds=90,
            credential_token=token,
            trusted_expected_remote=remote,
        )
        if fetched.returncode:
            raise IssueSnapshotUnavailable(
                "Could not fetch the pinned repository commit"
            )
        verified_ref = local_ref or "FETCH_HEAD"
        realized = await runner.run_args(
            ["git", "rev-parse", f"{verified_ref}^{{commit}}"]
        )
        if realized.returncode or realized.stdout.strip() != commit:
            raise IssueSnapshotUnavailable(
                "Repository snapshot does not match the pinned commit"
            )


async def _materialize(
    directory: Path,
    repository: str,
    commit: str,
    token: str,
    *,
    fetch_ref: str | None = None,
) -> Path:
    if not _COMMIT.fullmatch(commit) or not token:
        raise IssueSnapshotUnavailable(
            "Issue repository snapshot admission is incomplete"
        )
    remote = f"https://github.com/{repository}.git"
    workspace_service = AgentTeamWorkspaceService(directory)
    workspace = workspace_service.ensure_base_workspace(*repository.split("/"))
    runner = TrustedGitRunner(workspace, workspace_service)
    with sensitive_log_scope(token):
        initialized = await runner.run_args(["git", "init", "--quiet"])
        if initialized.returncode:
            raise IssueSnapshotUnavailable(
                "Could not initialize Issue repository snapshot"
            )
        await _fetch_verified_commit(runner, remote, commit, token, fetch_ref=fetch_ref)
    return workspace


@asynccontextmanager
async def open_issue_snapshot(
    github_app,
    repo,
    *,
    expected_repository: str,
    repository_external_id: object,
    issue_number: int,
    execution_key: tuple[str, str],
):
    """Use only the authorized repository and its persisted commit on retries."""
    try:
        repository = repo.full_name
        repository_id = repo.id
        if (
            not isinstance(repository, str)
            or not _REPOSITORY.fullmatch(repository)
            or any(part in {".", ".."} for part in repository.split("/"))
            or repository.casefold() != expected_repository.casefold()
            or type(repository_id) is not int
            or repository_id < 1
            or (
                repository_external_id is not None
                and str(repository_id) != str(repository_external_id)
            )
        ):
            raise IssueSnapshotUnavailable(
                "Issue repository identity could not be verified"
            )
        commit = await _pin(repo, repository_id, issue_number, execution_key)
        token = await asyncio.to_thread(
            _installation_token, github_app, *repository.split("/")
        )
    except IssueSnapshotUnavailable:
        raise
    except Exception:
        raise IssueSnapshotUnavailable(
            "Could not authorize an immutable Issue repository snapshot"
        ) from None

    with tempfile.TemporaryDirectory(prefix="sakura-issue-evidence-") as temporary:
        root = Path(temporary)
        try:
            workspace = await _materialize(root, repository, commit, token)
            adapter = await asyncio.to_thread(
                PinnedRepoAdapter,
                str(workspace),
                repository,
                commit,
            )
        except IssueSnapshotUnavailable:
            raise
        except Exception:
            raise IssueSnapshotUnavailable(
                "Could not open the pinned Issue repository commit"
            ) from None
        yield adapter
