"""Repository tools for human-directed conversations.

Model-issued writes are only proposals. The confirmation endpoint executes the
stored intent after a fresh permission check and one durable admission.
"""

import asyncio
import re
from typing import Annotated, Literal
from unicodedata import category

from github import GithubException
from pydantic import Field, StringConstraints

from backend.core.github_app import GitHubAppClient
from backend.services.github_read_tools import (
    GITHUB_READ_TOOLS,
    Branch,
    BranchArgs,
    Commit,
    ItemArgs,
    PositiveNumber,
    ToolArgs,
    parse_tool_arguments,
    tool_definition,
)
from backend.services.github_read_tools import (
    read_github_tool as read_github_tool,  # noqa: PLC0414 - Chat's existing dispatch export.
)
from backend.services.github_write_service import get_github_write_service

_REPOSITORY = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}")
_WRITE_PERMISSIONS = {"admin", "maintain", "write"}
_READ_PERMISSIONS = _WRITE_PERMISSIONS | {"read", "triage"}
Title = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)
]
Description = Annotated[str, StringConstraints(max_length=12_000)]


class RepositoryAccessError(RuntimeError):
    pass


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


class CommitFile(ToolArgs):
    path: Annotated[str, StringConstraints(min_length=1, max_length=240)]
    content: Annotated[str, StringConstraints(max_length=16_384)] | None


class ProposeCommitArgs(BranchArgs):
    head_sha: Commit
    message: Title
    files: Annotated[list[CommitFile], Field(min_length=1, max_length=8)]


class StartCloudArgs(ToolArgs):
    goal: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=12_000)
    ]
    base_branch: Branch | None = None
    issue_number: PositiveNumber | None = None


READ_TOOLS = GITHUB_READ_TOOLS | {
    "cloud_task": ("Read the status of an authorized cloud task", ItemArgs),
    "cloud_task_evidence": (
        "Read the recorded published pull request and commit of your own cloud task. "
        "The number is the cloud task ID. An empty artifacts list means publication is unconfirmed.",
        ItemArgs,
    ),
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
    "propose_commit": (
        "Propose one approved commit on an existing non-default branch at its exact head SHA. "
        "Read the branch first. Specify a message and each repository-relative path with its complete "
        "UTF-8 text, or null to delete the file. The user reviews all proposed changes before publication.",
        ProposeCommitArgs,
    ),
    "propose_cloud_task": (
        "Propose an isolated cloud coding task that can test changes and open a draft pull request after approval",
        StartCloudArgs,
    ),
}


def definitions() -> list[dict]:
    return [
        tool_definition(name, description, schema)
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


def validate_arguments(name: str, arguments: str | dict) -> dict:
    _, model = (READ_TOOLS | WRITE_TOOLS)[name]
    value = parse_tool_arguments(model, arguments)
    if name == "propose_commit":
        _validate_commit_files(value)
    return value


def _validate_commit_files(args: dict) -> None:
    message = args["message"]
    if any(ord(char) < 32 or ord(char) == 127 for char in message):
        raise ValueError("chat_commit_invalid_message")
    paths = set()
    byte_count = 0
    for file in args["files"]:
        path, content = file["path"], file["content"]
        parts = tuple(part.casefold() for part in path.split("/"))
        if (
            len(parts) > 8
            or any(
                not part or part in {".", "..", ".git"} or part.endswith((".", " "))
                for part in parts
            )
            or any(
                char in '\\:*?"<>|' or category(char) in {"Cc", "Cf", "Cs"}
                for char in path
            )
            or any(
                parts[: len(other)] == other or other[: len(parts)] == parts
                for other in paths
            )
        ):
            raise ValueError("chat_commit_invalid_path")
        paths.add(parts)
        if content is not None:
            if any(category(char) == "Cc" and char not in "\r\n\t" for char in content):
                raise ValueError("chat_commit_invalid_text")
            try:
                byte_count += len(content.encode("utf-8"))
            except UnicodeEncodeError:
                raise ValueError("chat_commit_invalid_text") from None
    if byte_count > 24_576:
        raise ValueError("chat_commit_too_large")


async def inspect_commit_proposal(repo, arguments: dict) -> None:
    await asyncio.to_thread(
        get_github_write_service().inspect_commit_target,
        repo,
        arguments["branch"],
        arguments["head_sha"],
    )


async def commit_actor_client(user_id: int):
    client = await GitHubAppClient().get_user_client(user_id)
    if client is None:
        raise RepositoryAccessError("chat_commit_user_access_required")
    return client


async def publish_commit(
    client,
    repository: str,
    repository_id: int,
    username: str,
    arguments: dict,
    action_id: str,
):
    def publish():
        try:
            return get_github_write_service().commit_at_expected_head(
                client,
                repository=repository,
                repository_id=repository_id,
                username=username,
                branch=arguments["branch"],
                expected_head=arguments["head_sha"],
                message=arguments["message"],
                files=arguments["files"],
                intent_id=action_id,
            )
        finally:
            client.close()

    return await asyncio.to_thread(publish)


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
