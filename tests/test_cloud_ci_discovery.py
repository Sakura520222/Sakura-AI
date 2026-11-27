import json
from datetime import UTC, datetime, timedelta
from hmac import digest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from backend.api import webhook
from backend.core.github_app import GitHubAppClient
from backend.models.agent_team_models import (
    AgentCloudCIRepair,
    AgentCloudSubmission,
    AgentTeamTask,
)
from backend.models.database import CIFailure
from backend.models.telegram_models import TelegramUser
from backend.services.agent_team import cloud_ci_discovery, cloud_ci_repair, cloud_tasks
from tests.test_billing_usage_attribution import sql_runtime as runtime_fixture

sql_runtime = runtime_fixture

NOW = datetime(2026, 11, 18, 12, tzinfo=UTC)
SHA = "b" * 40
INSTALLATION = 8765
WORKFLOW_ID = 9012
REPO = "Owner1/Project"
POLICY = {
    "administrator": "owner1",
    "base_branches": ["main", "release"],
    "head_prefixes": ["feature/"],
    "checks": ["tests"],
    "allowed_paths": ["src/"],
    "test_argv": ["python", "-m", "pytest"],
    "recovery": {"installation_id": INSTALLATION, "workflows": {"tests": WORKFLOW_ID}},
}


def test_policy_requires_exact_known_workflow_and_installation():
    rule = cloud_ci_repair.CIRepairRule.model_validate(POLICY)
    signed_only = cloud_ci_repair.CIRepairRule.model_validate(
        {key: value for key, value in POLICY.items() if key != "recovery"}
    )
    assert rule.digest() == signed_only.digest()  # Same repair write authority.
    for recovery in (
        {"installation_id": True, "workflows": {"tests": WORKFLOW_ID}},
        {"installation_id": INSTALLATION, "workflows": {"unknown": WORKFLOW_ID}},
        {"installation_id": INSTALLATION, "workflows": {"tests": "workflow.yml"}},
    ):
        with pytest.raises(ValueError):
            cloud_ci_repair.CIRepairRule.model_validate(
                {**POLICY, "recovery": recovery}
            )


def test_installation_lookup_denies_a_changed_installation_before_minting_token():
    integration = Mock()
    integration.get_installation.return_value = SimpleNamespace(id=INSTALLATION + 1)
    app = SimpleNamespace(integration=integration)
    assert (
        GitHubAppClient.get_repo_client(
            app, "Owner1", "Project", expected_installation_id=INSTALLATION
        )
        is None
    )
    integration.get_installation.assert_called_once_with(owner="Owner1", repo="Project")
    integration.get_access_token.assert_not_called()


@pytest.fixture
def github(monkeypatch):
    repo = Mock(full_name=REPO, id=44, archived=False, default_branch="main")
    origin = SimpleNamespace(full_name=REPO, id=44)
    fork = SimpleNamespace(full_name="Fork1/Project", id=45)

    def opened(number, branch, head_repo=origin, base="main"):
        return SimpleNamespace(
            number=number,
            state="open",
            head=SimpleNamespace(repo=head_repo, ref=branch, sha=SHA),
            base=SimpleNamespace(repo=origin, ref=base),
            html_url=f"https://github.com/{REPO}/pull/{number}",
        )

    pull = opened(12, "feature/fixture")
    repo.get_pull.return_value = pull

    def pulls(*, base=None, head=None, **_):
        if head == "Owner1:feature/fixture":
            return [opened(10, "feature/fixture", fork), pull]
        if base == "main":
            return [
                opened(10, "feature/fork", fork),
                opened(11, "private/fixture"),
                pull,
            ]
        return []

    repo.get_pulls.side_effect = pulls
    run = SimpleNamespace(
        id=23,
        workflow_id=WORKFLOW_ID,
        head_sha=SHA,
        run_attempt=2,
        name="tests",
        status="completed",
        conclusion="failure",
        head_branch=pull.head.ref,
        repository=origin,
        head_repository=origin,
        updated_at=NOW - timedelta(minutes=1),
    )
    repo.get_workflow.return_value.get_runs.return_value = [run]
    repo.get_workflow_run.return_value = run
    app = Mock()
    app.get_repo_client.return_value.get_repo.return_value = repo
    monkeypatch.setattr(cloud_ci_repair, "GitHubAppClient", lambda: app)
    return app, repo, pull, run


def test_samples_only_authorized_existing_open_heads(github):
    _, repo, _, _ = github
    rule = cloud_ci_repair.CIRepairRule.model_validate(POLICY)
    observed_repo, heads = cloud_ci_discovery._eligible_heads(REPO, rule)
    assert observed_repo is repo
    assert [item.pr_number for item in heads] == [12]
    assert [call.kwargs for call in repo.get_pulls.call_args_list] == [
        {"base": base, "state": "open", "sort": "updated", "direction": "desc"}
        for base in POLICY["base_branches"]
    ]


@pytest.mark.parametrize(
    "reason", ["newer_pending", "stale", "fork", "wrong_workflow", "wrong_branch"]
)
def test_rejects_unusable_github_observations(github, reason):
    _, repo, _, run = github
    rule = cloud_ci_repair.CIRepairRule.model_validate(POLICY)
    if reason == "newer_pending":
        pending = SimpleNamespace(**{**vars(run), "id": 24, "status": "queued"})
        repo.get_workflow.return_value.get_runs.return_value = [run, pending]
    elif reason == "stale":
        run.updated_at = NOW - timedelta(hours=2)
    elif reason == "fork":
        run.head_repository = SimpleNamespace(id=45)
    elif reason == "wrong_workflow":
        run.workflow_id = WORKFLOW_ID + 1
    else:
        run.head_branch = "feature/other"
    heads = (cloud_ci_discovery._RepairHead(12, "feature/fixture", SHA),)
    assert cloud_ci_discovery._probe_workflows(repo, heads, rule, NOW) == ()


@pytest.mark.asyncio
async def test_api_observation_can_admit_once_without_claiming_webhook_provenance(
    sql_runtime,
    monkeypatch,
    github,
):
    factory, _, _ = sql_runtime
    app, repo, _, _ = github
    policy = AsyncMock(return_value=json.dumps({REPO: POLICY}))
    monkeypatch.setattr(cloud_ci_repair, "get_dynamic_config_fresh", policy)
    monkeypatch.setattr(
        cloud_tasks, "get_dynamic_config_fresh", AsyncMock(return_value="")
    )
    monkeypatch.setattr(cloud_ci_discovery, "now_utc", lambda: NOW)
    monkeypatch.setattr(cloud_ci_repair, "now_utc", lambda: NOW)
    redis = Mock(set=AsyncMock(side_effect=[True, False, True, True]))
    monkeypatch.setattr(
        cloud_ci_discovery, "get_async_redis", AsyncMock(return_value=redis)
    )
    async with factory() as db:
        actor = await db.get(TelegramUser, 1)
        actor.role = "admin"
        await db.commit()

    await cloud_ci_discovery.discover_missed_cloud_ci_failures()
    async with factory() as db:
        failure = await db.scalar(select(CIFailure))
        assert failure.pr_number == 12
        assert failure.source == "workflow_run"
        assert failure.external_id == "23:2"
        assert failure.webhook_observed is False
        assert failure.output_summary is None
        evidence = cloud_ci_repair.CIWorkflowObservation.model_validate_json(
            failure.api_observation_json
        )
        assert (
            evidence.installation_id,
            evidence.repository_id,
            evidence.workflow_id,
        ) == (
            INSTALLATION,
            44,
            WORKFLOW_ID,
        )
        assert await db.scalar(select(AgentTeamTask)) is None

    schedules = repo.get_pulls.call_count
    await cloud_ci_discovery.discover_missed_cloud_ci_failures()
    assert repo.get_pulls.call_count == schedules
    assert redis.set.call_args.kwargs == {"nx": True, "ex": 900}
    await cloud_ci_discovery.discover_missed_cloud_ci_failures()
    async with factory() as db:
        assert len((await db.execute(select(CIFailure))).scalars().all()) == 1

    await cloud_ci_repair.admit_pending_ci_repairs()
    await cloud_ci_repair.admit_pending_ci_repairs()
    assert all(
        call.kwargs == {"expected_installation_id": INSTALLATION}
        for call in app.get_repo_client.call_args_list
    )
    probes = repo.get_workflow.call_count
    await cloud_ci_discovery.discover_missed_cloud_ci_failures()
    assert repo.get_workflow.call_count == probes
    async with factory() as db:
        assert len((await db.execute(select(AgentTeamTask))).scalars().all()) == 1
        receipt = await db.get(AgentCloudCIRepair, (REPO.casefold(), 12))
        assert receipt.status == "admitted"
        assert receipt.producer_key == f"workflow:{WORKFLOW_ID}"
        assert receipt.run_attempt == 2
        submission = await db.scalar(select(AgentCloudSubmission))
        assert submission.reference_context.startswith("GitHub API observation:")

    secret = "workflow-fixture-secret"
    monkeypatch.setattr(webhook.settings, "github_webhook_secret", secret)
    web = FastAPI()
    web.include_router(webhook.router, prefix="/api/webhook")
    payload = {
        "action": "completed",
        "repository": {"full_name": REPO, "id": repo.id},
        "workflow_run": {
            "id": 23,
            "workflow_id": WORKFLOW_ID,
            "name": "tests",
            "head_branch": "feature/fixture",
            "head_sha": SHA,
            "run_attempt": 2,
            "conclusion": "failure",
            "repository": {"id": repo.id},
            "head_repository": {"id": repo.id},
            "pull_requests": [{"number": 10}],  # A payload hint from a fork.
        },
    }
    body = json.dumps(payload).encode()
    headers = {
        "X-GitHub-Event": "workflow_run",
        "X-GitHub-Delivery": "workflow-run-fixture",
        "X-Hub-Signature-256": "sha256="
        + digest(secret.encode(), body, "sha256").hex(),
    }
    async with AsyncClient(
        transport=ASGITransport(app=web), base_url="https://webhook.test"
    ) as client:
        for _ in range(2):
            response = await client.post(
                "/api/webhook/github", content=body, headers=headers
            )
            assert response.status_code == 200
            assert response.json() == {"status": "accepted"}
    repo.get_pulls.assert_called_with(state="open", head="Owner1:feature/fixture")
    await cloud_ci_repair.admit_pending_ci_repairs()
    async with factory() as db:
        rows = (await db.execute(select(CIFailure))).scalars().all()
        assert len(rows) == 1
        assert rows[0].webhook_observed is True
        assert rows[0].api_observation_json is not None
        assert rows[0].pr_number == 12
        assert len((await db.execute(select(AgentTeamTask))).scalars().all()) == 1


def test_workflow_run_needs_one_open_pr_for_the_exact_branch_and_sha(github):
    _, repo, pull, _ = github
    rule = cloud_ci_repair.CIRepairRule.model_validate(POLICY)
    other_branch = SimpleNamespace(
        **{
            **vars(pull),
            "number": 13,
            "head": SimpleNamespace(**{**vars(pull.head), "ref": "feature/other"}),
        }
    )
    repo.get_pulls.side_effect = None
    repo.get_pulls.return_value = [other_branch, pull]
    assert (
        cloud_ci_repair._workflow_run_pr_number(REPO, repo.id, pull.head.ref, SHA, rule)
        == pull.number
    )
    repo.get_pulls.return_value.append(SimpleNamespace(**{**vars(pull), "number": 14}))
    assert (
        cloud_ci_repair._workflow_run_pr_number(REPO, repo.id, pull.head.ref, SHA, rule)
        is None
    )


def test_reverification_rejects_replaced_installation_policy_and_superseded_run(github):
    app, repo, _, run = github
    evidence = cloud_ci_repair.CIWorkflowObservation(
        installation_id=INSTALLATION,
        repository_id=44,
        workflow_id=WORKFLOW_ID,
        observed_at=NOW,
    )
    row = CIFailure(
        repo_full_name=REPO,
        pr_number=12,
        head_sha=SHA,
        source="workflow_run",
        name="tests",
        conclusion="failure",
        external_id="23:2",
        webhook_observed=False,
        api_observation_json=evidence.model_dump_json(),
    )
    wrong = cloud_ci_repair.CIRepairRule.model_validate(
        {
            **POLICY,
            "recovery": {**POLICY["recovery"], "installation_id": INSTALLATION + 1},
        }
    )
    assert cloud_ci_repair._verify_failure(row, wrong) is None
    app.get_repo_client.assert_not_called()
    newer = SimpleNamespace(**{**vars(run), "id": 24, "status": "queued"})
    repo.get_workflow.return_value.get_runs.return_value = [run, newer]
    rule = cloud_ci_repair.CIRepairRule.model_validate(POLICY)
    assert cloud_ci_repair._verify_failure(row, rule) is None


def test_signed_workflow_run_checks_exact_branch_repository_and_latest_attempt(github):
    _, repo, pull, run = github
    row = CIFailure(
        repo_full_name=REPO,
        pr_number=12,
        head_sha=SHA,
        source="workflow_run",
        name="tests",
        conclusion="failure",
        external_id="23:2",
        webhook_observed=True,
    )
    rule = cloud_ci_repair.CIRepairRule.model_validate(POLICY)
    other_branch = SimpleNamespace(
        **{**vars(run), "id": 25, "head_branch": "feature/other"}
    )
    repo.get_workflow.return_value.get_runs.return_value = [other_branch, run]
    verified = cloud_ci_repair._verify_failure(row, rule)
    assert (verified.run_id, verified.run_attempt) == (23, 2)
    repo.get_workflow.return_value.get_runs.assert_called_once_with(
        branch=pull.head.ref, head_sha=SHA
    )
    run.head_branch = other_branch.head_branch
    assert cloud_ci_repair._verify_failure(row, rule) is None
    run.head_branch = pull.head.ref
    run.head_repository = SimpleNamespace(id=repo.id + 1)
    assert cloud_ci_repair._verify_failure(row, rule) is None
    run.head_repository = run.repository
    run.workflow_id = WORKFLOW_ID + 1
    assert cloud_ci_repair._verify_failure(row, rule) is None
    run.workflow_id = WORKFLOW_ID
    run.run_attempt = 1
    with pytest.raises(cloud_ci_repair.PendingGitHubFailure):
        cloud_ci_repair._verify_failure(row, rule)
    run.run_attempt = 3
    assert cloud_ci_repair._verify_failure(row, rule) is None
