"""Realize the admitted pull request head through its authorized base repository."""

import asyncio
import tempfile
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from loguru import logger

from backend.services.agent_team.execution import TrustedGitRunner
from backend.services.agent_team.workspace_service import AgentTeamWorkspaceService
from backend.services.ai_reviewer.tools.pinned_repo_adapter import PinnedRepoAdapter
from backend.services.issues.repository_snapshot import (
    _COMMIT,
    _REPOSITORY,
    _fetch_verified_commit,
    _materialize,
)
from backend.services.pr_analyzer import PRAnalysis


class PRSnapshotUnavailable(RuntimeError):
    """An authorized immutable pull request tree could not be established."""


@dataclass(frozen=True)
class PRHeadEvidence:
    head_sha: str
    repo: PinnedRepoAdapter
    analysis: PRAnalysis
    context: dict[str, Any]

    def __post_init__(self) -> None:
        if (
            self.head_sha != self.repo.commit_sha
            or self.head_sha != self.analysis.head_sha
        ):
            raise PRSnapshotUnavailable("PR evidence spans multiple commits")


def _authorized_source(github_app, repo, pr_info):
    name = repo.full_name
    number = pr_info["pr_number"]
    if (
        pr_info.get("source_system_instance") != "github.com"
        or type(number) is not int
        or number <= 0
        or not isinstance(name, str)
        or not _REPOSITORY.fullmatch(name)
        or any(part in {".", ".."} for part in name.split("/"))
        or name.casefold() != pr_info["repo_full_name"].casefold()
        or type(repo.id) is not int
        or str(repo.id) != str(pr_info["repository_external_id"])
    ):
        raise PRSnapshotUnavailable("Could not verify the pull request repository")
    owner, repository = name.split("/")
    installation = github_app.integration.get_installation(owner=owner, repo=repository)
    if str(installation.id) != str(pr_info["installation_id"]):
        raise PRSnapshotUnavailable(
            "Pull request installation no longer matches admission"
        )
    return name, number, github_app.integration.get_access_token(installation.id).token


@asynccontextmanager
async def open_pr_snapshot(github_app, repo, pr_info, head_sha, *, diff_base_sha=None):
    """Fetch the GitHub PR ref without ever connecting to an untrusted fork remote."""
    if not isinstance(head_sha, str) or not _COMMIT.fullmatch(head_sha):
        raise PRSnapshotUnavailable("Pull request snapshot requires an admitted commit")
    with tempfile.TemporaryDirectory(prefix="sakura-pr-evidence-") as temporary:
        try:
            name, number, token = await asyncio.to_thread(
                _authorized_source, github_app, repo, pr_info
            )
            root = Path(temporary)
            workspace = await _materialize(
                root,
                name,
                head_sha,
                token,
                fetch_ref=f"refs/pull/{number}/head",
            )
            verified_base = head_sha if diff_base_sha == head_sha else None
            if (
                verified_base is None
                and isinstance(diff_base_sha, str)
                and _COMMIT.fullmatch(diff_base_sha)
            ):
                try:
                    runner = TrustedGitRunner(
                        workspace, AgentTeamWorkspaceService(root)
                    )
                    await _fetch_verified_commit(
                        runner,
                        f"https://github.com/{name}.git",
                        diff_base_sha,
                        token,
                        local_ref="refs/sakura/pr-diff-base",
                    )
                    verified_base = diff_base_sha
                except Exception:
                    logger.warning(
                        "PR comparison base unavailable for {}#{}", name, number
                    )
            adapter = await asyncio.to_thread(
                PinnedRepoAdapter,
                str(workspace),
                name,
                head_sha,
                verified_diff_base_sha=verified_base,
            )
        except PRSnapshotUnavailable:
            raise
        except Exception:
            raise PRSnapshotUnavailable(
                "Could not read the admitted pull request commit from its installation"
            ) from None
        yield adapter
