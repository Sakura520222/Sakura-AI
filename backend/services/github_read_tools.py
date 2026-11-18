"""Shared read-only GitHub tool schemas and repository-scoped queries."""

import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from itertools import islice
from typing import Annotated

from github.Repository import Repository
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from backend.core.log_sanitizer import sanitize_text

PositiveNumber = Annotated[int, Field(gt=0, le=2**31 - 1)]
ExternalID = Annotated[int, Field(gt=0, le=2**63 - 1)]
Branch = Annotated[str, StringConstraints(min_length=1, max_length=200)]
Commit = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{40}$")]
_LIST_LIMIT = 20
_DIAGNOSTIC_BYTE_LIMIT = 20_000


class ToolArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class ItemArgs(ToolArgs):
    number: PositiveNumber


class BranchArgs(ToolArgs):
    branch: Branch


class PRHeadArgs(ItemArgs):
    head_sha: Commit | None = None


class CheckRunsArgs(PRHeadArgs):
    check_run_id: ExternalID | None = None


class WorkflowRunsArgs(PRHeadArgs):
    run_id: ExternalID | None = None
    run_attempt: PositiveNumber | None = None


class WorkflowJobArgs(PRHeadArgs):
    run_id: ExternalID
    job_id: ExternalID
    run_attempt: PositiveNumber | None = None


GITHUB_READ_TOOLS = {
    "github_repository": ("Get the authorized repository and default branch", ToolArgs),
    "github_branch": ("Read an exact branch and its commit SHA", BranchArgs),
    "github_branches": ("List the first 20 branches and their commit SHAs", ToolArgs),
    "github_issue": ("Read an Issue and its first few discussion comments", ItemArgs),
    "github_pull_request": ("Read a pull request, branches and head SHA", ItemArgs),
    "github_pull_commits": ("Read the first 20 commits in a pull request", PRHeadArgs),
    "github_checks": (
        "List Check Runs on a PR head or read one exact check_run_id",
        CheckRunsArgs,
    ),
    "github_commit_status": (
        "Read the combined status and contexts for a PR head commit",
        PRHeadArgs,
    ),
    "github_workflow_runs": (
        "List Actions workflow runs on a PR head or read a run_id and its jobs",
        WorkflowRunsArgs,
    ),
    "github_workflow_job": (
        "Read an exact run_id and job_id on a PR head, its steps and GitHub log link",
        WorkflowJobArgs,
    ),
    "github_workflow_job_logs": (
        "Read a redacted, bounded log preview for an exact Actions job on a PR head",
        WorkflowJobArgs,
    ),
    "github_ci_diagnostics": (
        "Read stored Check output, annotations and failed CI steps for the pinned PR head",
        PRHeadArgs,
    ),
}


def tool_definition(name: str, description: str, schema: type[ToolArgs]) -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": schema.model_json_schema(),
        },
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


def parse_tool_arguments(schema: type[ToolArgs], arguments: str | dict) -> dict:
    parsed = (
        schema.model_validate_json(arguments)
        if isinstance(arguments, str)
        else schema.model_validate(arguments)
    )
    value = parsed.model_dump()
    if any(
        not _branch_is_valid(value[key])
        for key in ("branch", "base", "head", "base_branch")
        if value.get(key) is not None
    ):
        raise ValueError("chat_invalid_branch")
    if value.get("run_attempt") is not None and not value.get("run_id"):
        raise ValueError("github_run_id_required")
    return value


def _text(value, limit: int = 250) -> str:
    return sanitize_text(value)[:limit] if isinstance(value, str) else ""


def _item(value) -> dict:
    return {
        "number": value.number,
        "title": _text(value.title, 300),
        "body": _text(value.body, 6000),
        "state": value.state,
        "url": value.html_url,
    }


def _collection(key, items, project) -> dict:
    items = list(islice(items, _LIST_LIMIT + 1))
    return {
        key: [project(value) for value in items[:_LIST_LIMIT]],
        "truncated": len(items) > _LIST_LIMIT,
    }


def _current_head(repo, args):
    pr = repo.get_pull(args["number"])
    if pr.number != args["number"]:
        raise ValueError("github_pull_scope_mismatch")
    sha = pr.head.sha
    if args.get("head_sha") not in (None, sha):
        raise ValueError("github_head_changed")
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError("github_head_unavailable")
    return pr, sha


def _branch(value) -> dict:
    return {"branch": value.name, "sha": value.commit.sha}


def _check(value) -> dict:
    return {
        "id": value.id,
        "name": _text(value.name),
        "status": _text(value.status),
        "conclusion": _text(value.conclusion) or None,
    }


def _workflow(repo, value) -> dict:
    return {
        **_check(value),
        "run_attempt": value.run_attempt,
        "url": f"https://github.com/{repo.full_name}/actions/runs/{value.id}",
    }


def _run_at_head(repo, args, sha):
    run = repo.get_workflow_run(args["run_id"])
    if (
        run.id != args["run_id"]
        or run.head_sha != sha
        or args.get("run_attempt") not in (None, run.run_attempt)
    ):
        raise ValueError("github_run_scope_mismatch")
    return run


def _job_at_head(repo, args, sha):
    run = _run_at_head(repo, args, sha)
    job = repo.get_workflow_job(args["job_id"])
    if (
        job.head_sha != sha
        or job.id != args["job_id"]
        or job.run_id != run.id
        or job.run_attempt != run.run_attempt
    ):
        raise ValueError("github_job_scope_mismatch")
    return run, job


def _read_metadata(repo, name: str, args: dict) -> dict:
    if name == "github_repository":
        return {
            "name": repo.full_name,
            "default_branch": repo.default_branch,
            "url": repo.html_url,
        }
    if name == "github_branch":
        return _branch(repo.get_branch(args["branch"]))
    if name == "github_branches":
        return _collection("branches", repo.get_branches(), _branch)
    if name == "github_issue":
        issue = repo.get_issue(args["number"])
        if issue.pull_request is not None:
            raise ValueError("chat_expected_issue")
        return {
            **_item(issue),
            "comments": [
                _text(comment.body, 1200) for comment in islice(issue.get_comments(), 8)
            ],
        }

    pr, sha = _current_head(repo, args)
    head = {"head_sha": sha}
    if name == "github_pull_request":
        return {
            **_item(pr),
            **head,
            "head": pr.head.ref,
            "base": pr.base.ref,
            "draft": pr.draft,
        }
    if name == "github_pull_commits":
        return {
            **head,
            **_collection(
                "commits",
                pr.get_commits(),
                lambda item: {
                    "sha": item.sha,
                    "title": _text(item.commit.message).split("\n", 1)[0],
                },
            ),
        }
    if name == "github_workflow_runs":
        if args["run_id"] is not None:
            run = _run_at_head(repo, args, sha)
            return {
                **head,
                "run": _workflow(repo, run),
                **_collection("jobs", run.jobs(), _check),
            }
        return {
            **head,
            **_collection(
                "runs",
                repo.get_workflow_runs(head_sha=sha),
                lambda item: _workflow(repo, item),
            ),
        }
    if name == "github_workflow_job":
        run, job = _job_at_head(repo, args, sha)
        return {
            **head,
            "run": _workflow(repo, run),
            "job": _check(job),
            "log_url": f"https://github.com/{repo.full_name}/actions/runs/{run.id}/job/{job.id}",
            **_collection(
                "steps",
                job.steps or [],
                lambda step: {
                    "number": step.number,
                    "name": _text(step.name),
                    "status": _text(step.status),
                    "conclusion": _text(step.conclusion) or None,
                },
            ),
        }
    if name == "github_checks":
        if args["check_run_id"] is not None:
            check = repo.get_check_run(args["check_run_id"])
            if check.head_sha != sha or check.id != args["check_run_id"]:
                raise ValueError("github_check_scope_mismatch")
            return {**head, "check": _check(check)}
        return {
            **head,
            **_collection("checks", repo.get_commit(sha).get_check_runs(), _check),
        }
    if name == "github_commit_status":
        statuses = repo.get_commit(sha).get_combined_status()
        if statuses.sha != sha:
            raise ValueError("github_status_scope_mismatch")
        return {
            **head,
            "state": _text(statuses.state),
            "total_count": statuses.total_count,
            **_collection(
                "statuses",
                statuses.statuses,
                lambda item: {
                    "id": item.id,
                    "context": _text(item.context),
                    "state": _text(item.state),
                    "description": _text(item.description, 600),
                },
            ),
        }
    raise ValueError("github_unknown_read_tool")


def _confirmed_job_log_scope(repo, args):
    from backend.services.github_workflow_logs import GitHubJobLogScope

    pr, sha = _current_head(repo, args)
    run, job = _job_at_head(repo, args, sha)
    return GitHubJobLogScope(
        repo.full_name, pr.number, sha, run.id, run.run_attempt, job.id
    )


def _bounded_diagnostics(records: list[dict]) -> dict:
    evidence = []
    remaining = _DIAGNOSTIC_BYTE_LIMIT
    omitted = 0
    for row in records:
        # Preserve the stored diagnostic text as a whole where it fits the
        # tool output budget. Never forward provider links or unvetted fields.
        item = {
            key: sanitize_text(value)
            for key in (
                "source",
                "external_id",
                "name",
                "conclusion",
                "output_title",
                "output_summary",
                "output_text",
            )
            if isinstance(value := row.get(key), str)
        }
        for collection, keys in (
            (
                "annotations",
                (
                    "path",
                    "start_line",
                    "end_line",
                    "message",
                    "level",
                    "annotation_level",
                ),
            ),
            ("failed_steps", ("name", "conclusion")),
        ):
            raw = row.get(collection)
            values = (
                [entry for entry in raw if isinstance(entry, dict)]
                if isinstance(raw, list)
                else []
            )
            item[collection] = [
                {
                    key: sanitize_text(value) if isinstance(value, str) else value
                    for key in keys
                    if isinstance(value := entry.get(key), (str, int))
                }
                for entry in values[:_LIST_LIMIT]
            ]
            item[f"{collection}_omitted"] = max(0, len(values) - _LIST_LIMIT)
        item["annotations_omitted"] += row.get("omitted_annotations", 0)
        size = len(json.dumps(item, ensure_ascii=False, separators=(",", ":")).encode())
        if size > remaining or len(evidence) >= _LIST_LIMIT:
            omitted += 1
            continue
        evidence.append(item)
        remaining -= size
    return {
        "source": "recorded_ci_diagnostics",
        "failures": evidence,
        "omitted_records": omitted
        + max((row.get("omitted_records", 0) for row in records), default=0),
    }


async def read_github_tool(
    repo,
    name: str,
    args: dict,
    *,
    reauthorize: Callable[[], Awaitable[Repository]] | None = None,
) -> dict:
    """Execute one validated read against a freshly authorized repository."""
    if name not in GITHUB_READ_TOOLS:
        raise ValueError("github_unknown_read_tool")
    if name == "github_workflow_job_logs":
        from backend.services.github_workflow_logs import read_verified_job_log

        if reauthorize is None:
            raise ValueError("github_log_authorization_required")
        scope = await asyncio.to_thread(_confirmed_job_log_scope, repo, args)
        preview = await read_verified_job_log(scope)
        current = await reauthorize()
        if (
            current.id != repo.id
            or current.full_name.casefold() != scope.repository.casefold()
        ):
            raise ValueError("github_repository_changed")
        await asyncio.to_thread(
            _current_head,
            current,
            {"number": scope.pr_number, "head_sha": scope.head_sha},
        )
        return {
            "head_sha": scope.head_sha,
            "run_id": scope.run_id,
            "run_attempt": scope.run_attempt,
            "job_id": scope.job_id,
            **preview,
        }
    if name != "github_ci_diagnostics":
        return await asyncio.to_thread(_read_metadata, repo, name, args)
    from backend.services.ci_failure_service import CIFailureService

    pr, sha = await asyncio.to_thread(_current_head, repo, args)
    records = await CIFailureService().fetch_for_pull_request(
        repo.full_name, pr.number, sha
    )
    return {"head_sha": sha, **_bounded_diagnostics(records)}
