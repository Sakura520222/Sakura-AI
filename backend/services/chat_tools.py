"""Repository tools for human-directed conversations.

Model-issued writes are only proposals. The confirmation endpoint executes the
stored intent after a fresh permission check and one durable admission.
"""

import asyncio
import re
from typing import Annotated, Literal

from github import GithubException
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from backend.core.github_app import GitHubAppClient
from backend.core.log_sanitizer import sanitize_text

_REPOSITORY = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}")
_WRITE_PERMISSIONS = {"admin", "maintain", "write"}
_READ_PERMISSIONS = _WRITE_PERMISSIONS | {"read", "triage"}
PositiveNumber = Annotated[int, Field(gt=0, le=2**31 - 1)]
Title = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)
]
Description = Annotated[str, StringConstraints(max_length=12_000)]
Branch = Annotated[str, StringConstraints(min_length=1, max_length=200)]
Commit = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{40}$")]


class RepositoryAccessError(RuntimeError):
    pass


class ToolArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class ItemArgs(ToolArgs):
    number: PositiveNumber


class BranchArgs(ToolArgs):
    branch: Branch


class CreateIssueArgs(ToolArgs):
    title: Title
    body: Description


class UpdateIssueArgs(ItemArgs):
    title: Title
    body: Description


class CreateBranchArgs(BranchArgs):
    sha: Commit


class CreatePullArgs(ToolArgs):
    title: Title
    body: Description
    base: Branch
    head: Branch
    head_sha: Commit
    draft: bool = True


class StartCloudArgs(ToolArgs):
    goal: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=12_000)
    ]
    base_branch: Branch | None = None
    issue_number: PositiveNumber | None = None


READ_TOOLS = {
    "github_repository": ("Get the selected repository and default branch", ToolArgs),
    "github_branch": ("Get a branch and its commit SHA", BranchArgs),
    "github_issue": ("Read an Issue and its first few discussion comments", ItemArgs),
    "github_pull_request": ("Read a pull request and its head SHA", ItemArgs),
    "github_checks": ("Read GitHub checks on a pull request's current head", ItemArgs),
    "github_workflow_runs": (
        "Read Actions runs for a pull request's current head",
        ItemArgs,
    ),
    "github_pull_commits": ("Read the commits in a pull request", ItemArgs),
    "cloud_task": ("Read the status of an authorized cloud task", ItemArgs),
}
WRITE_TOOLS = {
    "propose_create_issue": (
        "Propose creating an Issue for the user to confirm",
        CreateIssueArgs,
    ),
    "propose_update_issue": (
        "Propose updating an Issue title and body for the user to confirm",
        UpdateIssueArgs,
    ),
    "propose_create_branch": (
        "Propose creating a branch at an exact commit for the user to confirm",
        CreateBranchArgs,
    ),
    "propose_create_pull_request": (
        "Propose a pull request for the user to confirm",
        CreatePullArgs,
    ),
    "propose_cloud_task": (
        "Propose an isolated cloud coding task that can test changes and open a draft pull request after approval",
        StartCloudArgs,
    ),
}


def definitions() -> list[dict]:
    return [
        {
            "type": "function",
            "function": {
                "name": name,
                "description": description,
                "parameters": schema.model_json_schema(),
            },
        }
        for name, (description, schema) in (READ_TOOLS | WRITE_TOOLS).items()
    ]


def valid_repository(value: str) -> bool:
    return bool(_REPOSITORY.fullmatch(value)) and value.split("/")[1] not in {".", ".."}


def _open_repository(repository: str, username: str, write: bool):
    if not valid_repository(repository) or not username:
        raise RepositoryAccessError("chat_repository_denied")
    owner, name = repository.split("/", 1)
    client = GitHubAppClient().get_repo_client(owner, name)
    if client is None:
        raise RepositoryAccessError("chat_github_app_required")
    repo = client.get_repo(repository)
    if repo.full_name.casefold() != repository.casefold():
        raise RepositoryAccessError("chat_repository_denied")
    allowed = _WRITE_PERMISSIONS if write else _READ_PERMISSIONS
    if (
        (write and repo.archived)
        or owner.casefold() != username.casefold()
        and repo.get_collaborator_permission(username) not in allowed
    ):
        raise RepositoryAccessError("chat_repository_denied")
    return repo


async def open_repository(repository: str, username: str, *, write: bool = False):
    try:
        return await asyncio.to_thread(_open_repository, repository, username, write)
    except GithubException as exc:
        if exc.status in {403, 404}:
            raise RepositoryAccessError("chat_repository_denied") from exc
        raise RepositoryAccessError("chat_github_unavailable") from exc


def _item(value) -> dict:
    return {
        "number": value.number,
        "title": sanitize_text(value.title or "")[:300],
        "body": sanitize_text(value.body or "")[:6000],
        "state": value.state,
        "url": value.html_url,
    }


def _branch_is_valid(value: str) -> bool:
    return (
        bool(re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_/.-]{0,199}", value))
        and ".." not in value
        and value != "HEAD"
        and not value.endswith(".")
        and all(
            part and not part.startswith(".") and not part.endswith(".lock")
            for part in value.split("/")
        )
    )


def validate_arguments(name: str, arguments: str | dict) -> dict:
    _, model = (READ_TOOLS | WRITE_TOOLS)[name]
    parsed = (
        model.model_validate_json(arguments)
        if isinstance(arguments, str)
        else model.model_validate(arguments)
    )
    value = parsed.model_dump()
    if any(
        not _branch_is_valid(value[key])
        for key in ("branch", "base", "head", "base_branch")
        if value.get(key) is not None
    ):
        raise ValueError("chat_invalid_branch")
    return value


def read_github_tool(repo, name: str, args: dict) -> dict:
    if name == "github_repository":
        return {
            "name": repo.full_name,
            "default_branch": repo.default_branch,
            "url": repo.html_url,
        }
    if name == "github_branch":
        branch = repo.get_branch(args["branch"])
        return {"branch": branch.name, "sha": branch.commit.sha}
    if name == "github_issue":
        from itertools import islice

        issue = repo.get_issue(args["number"])
        if issue.pull_request is not None:
            raise ValueError("chat_expected_issue")
        return {
            **_item(issue),
            "comments": [
                sanitize_text(comment.body or "")[:1200]
                for comment in islice(issue.get_comments(), 8)
            ],
        }
    pr = repo.get_pull(args["number"])
    if name == "github_pull_request":
        return {
            **_item(pr),
            "head_sha": pr.head.sha,
            "base": pr.base.ref,
            "draft": pr.draft,
        }
    from itertools import islice

    if name == "github_workflow_runs":
        return {
            "head_sha": pr.head.sha,
            "runs": [
                {
                    "name": run.name,
                    "status": run.status,
                    "conclusion": run.conclusion,
                    "url": run.html_url,
                }
                for run in islice(repo.get_workflow_runs(head_sha=pr.head.sha), 20)
            ],
        }
    if name == "github_pull_commits":
        return {
            "head_sha": pr.head.sha,
            "commits": [
                {
                    "sha": item.sha,
                    "title": sanitize_text(item.commit.message).split("\n", 1)[0][:250],
                }
                for item in islice(pr.get_commits(), 20)
            ],
        }
    commit = repo.get_commit(pr.head.sha)
    return {
        "head_sha": pr.head.sha,
        "checks": [
            {"name": check.name, "status": check.status, "conclusion": check.conclusion}
            for check in islice(commit.get_check_runs(), 20)
        ],
    }


def perform_github_write(
    repo,
    name: str,
    args: dict,
) -> dict[str, str | int | Literal[True]]:
    if name == "propose_create_issue":
        issue = repo.create_issue(title=args["title"], body=args["body"])
        return {"number": issue.number, "url": issue.html_url}
    if name == "propose_update_issue":
        issue = repo.get_issue(args["number"])
        if issue.pull_request is not None:
            raise ValueError("chat_expected_issue")
        issue.edit(title=args["title"], body=args["body"])
        return {"number": issue.number, "url": issue.html_url}
    if name == "propose_create_branch":
        repo.get_commit(args["sha"])
        branch = repo.create_git_ref(f"refs/heads/{args['branch']}", args["sha"])
        return {"branch": args["branch"], "sha": branch.object.sha}
    if name == "propose_create_pull_request":
        if repo.get_branch(args["head"]).commit.sha != args["head_sha"]:
            raise ValueError("chat_head_changed")
        pr = repo.create_pull(
            title=args["title"],
            body=args["body"],
            base=args["base"],
            head=args["head"],
            draft=args["draft"],
        )
        return {"number": pr.number, "url": pr.html_url}
    raise ValueError("chat_unknown_tool")
