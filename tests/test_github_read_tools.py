"""Scoped repository metadata and persisted CI evidence for Chat and Cloud."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from backend.models import database
from backend.models.database import CIFailure
from backend.services import chat_tools, github_read_tools, github_workflow_logs
from backend.services.agent_team import cloud_tasks
from backend.services.agent_team.network_policy import AgentTeamNetworkPolicy
from backend.services.agent_team.tools import github_read_tool, registry
from backend.services.billing_context import BillingContext, bind_billing_context
from tests.test_billing_wallet import SQLSession

SHA = "a" * 40
OLD_SHA = "b" * 40


def arguments(name, **values):
    return chat_tools.validate_arguments(name, values)


@pytest.fixture
def repository():
    repo = Mock()
    repo.full_name = "Owner/Project"
    repo.id = 13
    repo.get_pull.return_value = SimpleNamespace(
        number=9, head=SimpleNamespace(sha=SHA)
    )
    return repo


def test_shared_tool_definitions_reject_target_and_url_overrides():
    definitions = {item["function"]["name"]: item for item in chat_tools.definitions()}
    for name in github_read_tools.GITHUB_READ_TOOLS:
        assert github_read_tool.GitHubReadTool(name).get_schema() == definitions[name]
    with pytest.raises(ValidationError):
        arguments(
            "github_workflow_job",
            number=9,
            run_id=20,
            job_id=30,
            url="https://example.test",
        )
    with pytest.raises(ValidationError):
        arguments("github_commit_status", number=9, repository="Other/Private")


@pytest.mark.asyncio
async def test_list_branches_is_bounded(repository):
    repository.get_branches.return_value = [
        SimpleNamespace(name=f"feature/{i}", commit=SimpleNamespace(sha=SHA))
        for i in range(25)
    ]
    listed = await github_read_tools.read_github_tool(
        repository, "github_branches", arguments("github_branches")
    )
    assert len(listed["branches"]) == 20
    assert listed["branches"][0] == {"branch": "feature/0", "sha": SHA}
    assert listed["truncated"]


@pytest.mark.asyncio
async def test_check_and_status_reads_stay_on_the_pr_head(repository):
    check = SimpleNamespace(
        id=20, name="tests", status="completed", conclusion="success", head_sha=SHA
    )
    commit = repository.get_commit.return_value
    commit.get_check_runs.return_value = [check]
    commit.get_combined_status.return_value = SimpleNamespace(
        sha=SHA,
        state="success",
        total_count=1,
        statuses=[
            SimpleNamespace(
                id=30,
                context="build",
                state="success",
                description="Compilation passed",
                target_url="https://untrusted.test/log",
            ),
        ],
    )
    with pytest.raises(ValueError, match="github_head_changed"):
        await github_read_tools.read_github_tool(
            repository,
            "github_checks",
            arguments("github_checks", number=9, head_sha=OLD_SHA),
        )
    repository.get_commit.assert_not_called()
    result = await github_read_tools.read_github_tool(
        repository,
        "github_checks",
        arguments("github_checks", number=9),
    )
    assert result["checks"][0]["id"] == 20
    repository.get_commit.assert_called_once_with(SHA)

    repository.get_check_run.return_value = SimpleNamespace(head_sha=OLD_SHA)
    with pytest.raises(ValueError, match="github_check_scope_mismatch"):
        await github_read_tools.read_github_tool(
            repository,
            "github_checks",
            arguments("github_checks", number=9, check_run_id=20),
        )
    result = await github_read_tools.read_github_tool(
        repository,
        "github_commit_status",
        arguments("github_commit_status", number=9, head_sha=SHA),
    )
    assert result["state"] == "success"
    assert result["statuses"] == [
        {
            "id": 30,
            "context": "build",
            "state": "success",
            "description": "Compilation passed",
        }
    ]


@pytest.mark.asyncio
async def test_job_reads_bind_head_run_and_attempt_and_construct_log_link(repository):
    run = SimpleNamespace(
        id=21,
        run_attempt=2,
        head_sha=SHA,
        name="CI",
        status="completed",
        conclusion="failure",
        jobs=list,
    )
    job = SimpleNamespace(
        id=42,
        run_id=21,
        run_attempt=2,
        head_sha=SHA,
        name="unit",
        status="completed",
        conclusion="failure",
        html_url="https://untrusted.test/log",
        steps=[
            SimpleNamespace(
                number=7, name="Run tests", status="completed", conclusion="failure"
            )
        ],
    )
    repository.get_workflow_run.return_value = run
    repository.get_workflow_job.return_value = job
    with pytest.raises(ValueError, match="github_run_scope_mismatch"):
        await github_read_tools.read_github_tool(
            repository,
            "github_workflow_job",
            arguments(
                "github_workflow_job", number=9, run_id=21, job_id=42, run_attempt=1
            ),
        )
    repository.get_workflow_job.assert_not_called()
    result = await github_read_tools.read_github_tool(
        repository,
        "github_workflow_job",
        arguments("github_workflow_job", number=9, run_id=21, job_id=42, run_attempt=2),
    )
    assert result["head_sha"] == SHA and result["run"]["run_attempt"] == 2
    assert result["steps"][0]["conclusion"] == "failure"
    assert (
        result["log_url"] == "https://github.com/Owner/Project/actions/runs/21/job/42"
    )
    job.run_id = 55
    with pytest.raises(ValueError, match="github_job_scope_mismatch"):
        await github_read_tools.read_github_tool(
            repository,
            "github_workflow_job",
            arguments("github_workflow_job", number=9, run_id=21, job_id=42),
        )


@pytest.mark.asyncio
async def test_job_log_reads_only_after_job_is_verified_and_rechecks_head(
    repository, monkeypatch
):
    fetch = AsyncMock(
        return_value={"log_excerpt": "test passed\n", "log_truncated": False}
    )
    monkeypatch.setattr(github_workflow_logs, "read_verified_job_log", fetch)
    repository.get_workflow_run.return_value = SimpleNamespace(
        id=21, run_attempt=2, head_sha=SHA
    )
    repository.get_workflow_job.return_value = SimpleNamespace(
        id=42, run_id=21, run_attempt=1, head_sha=SHA
    )
    params = arguments(
        "github_workflow_job_logs", number=9, run_id=21, job_id=42, head_sha=SHA
    )
    reauthorize = AsyncMock(return_value=repository)

    with pytest.raises(ValueError, match="github_job_scope_mismatch"):
        await github_read_tools.read_github_tool(
            repository, "github_workflow_job_logs", params, reauthorize=reauthorize
        )
    fetch.assert_not_awaited()

    repository.get_workflow_job.return_value.run_attempt = 2
    result = await github_read_tools.read_github_tool(
        repository, "github_workflow_job_logs", params, reauthorize=reauthorize
    )
    assert result == {
        "head_sha": SHA,
        "run_id": 21,
        "run_attempt": 2,
        "job_id": 42,
        "log_excerpt": "test passed\n",
        "log_truncated": False,
    }
    fetch.assert_awaited_once_with(
        github_workflow_logs.GitHubJobLogScope("Owner/Project", 9, SHA, 21, 2, 42)
    )

    repository.get_pull.side_effect = [
        SimpleNamespace(number=9, head=SimpleNamespace(sha=SHA)),
        SimpleNamespace(number=9, head=SimpleNamespace(sha=OLD_SHA)),
    ]
    with pytest.raises(ValueError, match="github_head_changed"):
        await github_read_tools.read_github_tool(
            repository, "github_workflow_job_logs", params, reauthorize=reauthorize
        )


@pytest.mark.asyncio
async def test_job_log_discards_preview_when_repository_access_is_revoked(
    repository, monkeypatch
):
    repository.get_workflow_run.return_value = SimpleNamespace(
        id=21, run_attempt=2, head_sha=SHA
    )
    repository.get_workflow_job.return_value = SimpleNamespace(
        id=42, run_id=21, run_attempt=2, head_sha=SHA
    )
    fetch = AsyncMock(
        return_value={"log_excerpt": "test output", "log_truncated": False}
    )
    monkeypatch.setattr(github_workflow_logs, "read_verified_job_log", fetch)
    params = arguments("github_workflow_job_logs", number=9, run_id=21, job_id=42)
    denied = AsyncMock(
        side_effect=chat_tools.RepositoryAccessError("chat_repository_denied")
    )
    with pytest.raises(ValueError, match="github_log_authorization_required"):
        await github_read_tools.read_github_tool(
            repository, "github_workflow_job_logs", params
        )
    fetch.assert_not_awaited()
    with pytest.raises(chat_tools.RepositoryAccessError):
        await github_read_tools.read_github_tool(
            repository, "github_workflow_job_logs", params, reauthorize=denied
        )
    fetch.assert_awaited_once()
    denied.assert_awaited_once()


@pytest.mark.asyncio
async def test_diagnostics_isolate_repo_pr_and_head_and_bound_untrusted_text(
    repository, monkeypatch, tmp_path
):
    engine = create_engine(f"sqlite:///{tmp_path / 'ci.sqlite'}")
    CIFailure.__table__.create(engine)

    @asynccontextmanager
    async def sessions():
        with Session(engine) as session:
            yield SQLSession(session)

    monkeypatch.setattr(database, "async_session", sessions)

    def record(name, *, repo="owner/project", pr=9, sha=SHA, output=""):
        return CIFailure(
            repo_owner=repo.split("/")[0],
            repo_name=repo.split("/")[1],
            repo_full_name=repo,
            pr_number=pr,
            head_sha=sha,
            source="check_run",
            name=name,
            conclusion="failure",
            external_id=name,
            output_text=output,
            details_url="https://untrusted.test/log?token=private",
        )

    try:
        with Session(engine) as session:
            session.add_all(
                [
                    record(
                        "build",
                        output="Run failed\nAuthorization: Bearer very-secret-content",
                    ),
                    record("large", output="z" * 25_000),
                    record("different_pr", pr=10),
                    record("different_sha", sha=OLD_SHA),
                    record("different_repo", repo="other/project"),
                ]
            )
            session.commit()
        result = await github_read_tools.read_github_tool(
            repository,
            "github_ci_diagnostics",
            arguments("github_ci_diagnostics", number=9, head_sha=SHA),
        )
    finally:
        engine.dispose()
    assert result["head_sha"] == SHA
    assert [row["name"] for row in result["failures"]] == ["build"]
    assert result["omitted_records"] == 1
    assert "very-secret-content" not in result["failures"][0]["output_text"]
    assert "details_url" not in result["failures"][0]


@pytest.mark.asyncio
async def test_cloud_tool_fences_generation_and_reuses_current_actor_acl(
    repository, monkeypatch
):
    task = SimpleNamespace(
        source_type="cloud",
        billing_operation_id="binding",
        resume_count=2,
        repo_full_name="Owner/Project",
        started_by="owner",
    )

    @asynccontextmanager
    async def sessions():
        yield SimpleNamespace(get=AsyncMock(return_value=task))

    monkeypatch.setattr(database, "async_session", sessions)
    policy = AsyncMock()
    reopen = AsyncMock(return_value=repository)
    monkeypatch.setattr(cloud_tasks, "require_cloud_task_scope", policy)
    monkeypatch.setattr(github_read_tool, "open_repository", reopen)
    monkeypatch.setattr(
        github_read_tool, "current_cloud_delivery_generation", lambda: 1
    )
    repository.default_branch = "main"
    repository.html_url = "https://github.com/Owner/Project"
    context = SimpleNamespace(extra={"cloud_github_read": True})
    tool = github_read_tool.GitHubReadTool("github_repository")
    billing = BillingContext(
        1, "binding", "agent", {"agent_task_id": 2, "repo_full_name": "Owner/Project"}
    )
    with bind_billing_context(billing):
        stale = await tool.execute({}, context)
        assert stale.error_code == "GITHUB_SCOPE_CHANGED"
        reopen.assert_not_awaited()
        monkeypatch.setattr(
            github_read_tool, "current_cloud_delivery_generation", lambda: 2
        )
        current = await tool.execute({}, context)
    assert current.success and current.output["name"] == "Owner/Project"
    policy.assert_awaited_once_with(task)
    reopen.assert_awaited_once_with("Owner/Project", "owner")


@pytest.mark.asyncio
async def test_cloud_tools_hidden_without_cloud_scope_and_in_offline_policy(
    monkeypatch,
):
    policy = AsyncMock(return_value=AgentTeamNetworkPolicy.WEB_TOOLS)
    monkeypatch.setattr(registry, "get_agent_team_network_policy", policy)
    monkeypatch.setattr(registry, "skills_enabled", AsyncMock(return_value=True))
    assert not any(
        item["function"]["name"] == "github_commit_status"
        for item in await registry.get_tool_definitions_fresh()
    )
    ctx = SimpleNamespace(
        executor=None,
        extra={"cloud_github_read": True},
        subagents=None,
        active_skill_tools={},
        allows_skill_tool=lambda _: True,
    )
    assert any(
        item["function"]["name"] == "github_commit_status"
        for item in await registry.get_tool_definitions_fresh(ctx=ctx)
    )
    policy.return_value = AgentTeamNetworkPolicy.OFFLINE
    assert not any(
        item["function"]["name"] == "github_commit_status"
        for item in await registry.get_tool_definitions_fresh(ctx=ctx)
    )
