import asyncio
import json
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio
from sqlalchemy import select

from backend.models.agent_team_models import (
    AgentCloudCIRepair,
    AgentCloudPublication,
    AgentTeamTask,
)
from backend.models.database import CIFailure
from backend.models.telegram_models import TelegramUser
from backend.services.agent_team import cloud_ci_repair, cloud_tasks
from backend.services.agent_team.execution import ExecutionResult
from tests.test_billing_usage_attribution import sql_runtime as runtime_fixture

sql_runtime = runtime_fixture

SHA = "a" * 40
REPAIR_SHA = "b" * 40
CONFIG = {
    "administrator": "owner1",
    "base_branches": ["main"],
    "head_prefixes": ["feature/"],
    "checks": ["tests"],
    "allowed_paths": ["src/", "requirements.txt"],
    "test_argv": ["python", "-m", "pytest", "-q"],
}


def failure(**overrides):
    return CIFailure(
        **{
            "repo_owner": "Owner1",
            "repo_name": "Project",
            "repo_full_name": "Owner1/Project",
            "pr_number": 12,
            "head_sha": SHA,
            "source": "check_run",
            "name": "tests",
            "conclusion": "failure",
            "external_id": "72",
            "webhook_observed": True,
            **overrides,
        }
    )


def test_policy_is_exact_and_excludes_workflow_paths():
    rule = cloud_ci_repair.CIRepairRule.model_validate(CONFIG)
    cloud_ci_repair._validate_change_scope(rule, ["src/parser.py", "requirements.txt"])
    for path in ("src2/parser.py", ".github/workflows/ci.yaml", "src/../private.txt"):
        with pytest.raises(cloud_tasks.CloudTaskError, match="ci_repair_path_denied"):
            cloud_ci_repair._validate_change_scope(rule, [path])
    with pytest.raises(ValueError):
        cloud_ci_repair.parse_ci_repair_policy(
            json.dumps({"Owner1/Project": CONFIG, "owner1/project": CONFIG})
        )


def test_retired_model_timeout_and_its_digest_are_rejected():
    rule = cloud_ci_repair.CIRepairRule.model_validate(CONFIG)
    with pytest.raises(ValueError, match="model_timeout_seconds"):
        cloud_ci_repair.CIRepairRule.model_validate(
            {**CONFIG, "model_timeout_seconds": 120}
        )
    assert rule.matches_digest(rule.digest())

    historical = (
        rule.model_dump_json(exclude={"recovery"})[:-1]
        + ',"model_timeout_seconds":120}'
    )
    assert not rule.matches_digest(sha256(historical.encode()).hexdigest())


def test_github_source_requires_exact_current_pr_head_and_current_check(monkeypatch):
    repo = Mock()
    repo.full_name = "Owner1/Project"
    repo.archived = False
    repo.default_branch = "main"
    ref_repo = SimpleNamespace(full_name=repo.full_name)
    pr = SimpleNamespace(
        state="open",
        head=SimpleNamespace(repo=ref_repo, ref="feature/fixture", sha=SHA),
        base=SimpleNamespace(repo=ref_repo, ref="main"),
        html_url="https://github.com/Owner1/Project/pull/12",
    )
    repo.get_pull.return_value = pr
    check = SimpleNamespace(
        id=72,
        name="tests",
        head_sha=SHA,
        status="completed",
        conclusion="failure",
        check_suite_id=61,
        app=SimpleNamespace(id=11),
    )
    repo.get_check_run.return_value = check
    repo.get_commit.return_value.get_check_runs.return_value = [check]
    github = Mock()
    github.get_repo_client.return_value.get_repo.return_value = repo
    monkeypatch.setattr(cloud_ci_repair, "GitHubAppClient", lambda: github)
    rule = cloud_ci_repair.CIRepairRule.model_validate(CONFIG)
    assert cloud_ci_repair._verify_failure(failure(), rule).run_id == 61

    pr.head.sha = "b" * 40
    assert cloud_ci_repair._verify_failure(failure(), rule) is None
    pr.head.sha = SHA
    repo.get_commit.return_value.get_check_runs.return_value = [
        SimpleNamespace(id=73, app=check.app)
    ]
    assert cloud_ci_repair._verify_failure(failure(), rule) is None


@pytest.mark.asyncio
async def test_replayed_or_followup_failure_cannot_admit_second_automatic_repair(
    sql_runtime, monkeypatch
):
    factory, _, _ = sql_runtime
    raw = json.dumps({"Owner1/Project": CONFIG})
    monkeypatch.setattr(
        cloud_ci_repair, "get_dynamic_config_fresh", AsyncMock(return_value=raw)
    )
    monkeypatch.setattr(
        cloud_tasks, "get_dynamic_config_fresh", AsyncMock(return_value="")
    )
    verify = Mock(
        return_value=cloud_ci_repair.VerifiedFailure(
            "Owner1/Project",
            SHA,
            "feature/fixture",
            "main",
            "https://github.com/Owner1/Project/pull/12",
            "check_run",
            72,
            61,
            None,
        )
    )
    monkeypatch.setattr(cloud_ci_repair, "_verify_failure", verify)
    async with factory() as db:
        actor = await db.get(TelegramUser, 1)
        actor.role = "super_admin"
        db.add(failure())
        await db.commit()
    await cloud_ci_repair.admit_pending_ci_repairs()
    async with factory() as db:
        db.add(failure(external_id="73", head_sha="b" * 40))
        await db.commit()
    await cloud_ci_repair.admit_pending_ci_repairs()
    verify.assert_called_once()
    async with factory() as db:
        tasks = (await db.execute(select(AgentTeamTask))).scalars().all()
        assert len(tasks) == 1
        task = tasks[0]
        assert task.pr_number == 12
        assert task.base_commit_sha == SHA
        assert json.dumps(CONFIG["allowed_paths"]) in task.summary
        assert json.dumps(CONFIG["test_argv"]) in task.summary
        assert "call finish_task immediately" in task.summary
        assert task.billing_user_id is None
        receipt = await db.get(AgentCloudCIRepair, ("owner1/project", 12))
        assert receipt.status == "admitted"
        assert receipt.task_id == task.id
        assert receipt.external_id == 72


@pytest.mark.asyncio
async def test_next_failure_is_durable_and_returns_control_without_second_fix(
    sql_runtime, monkeypatch
):
    factory, _, _ = sql_runtime
    raw = json.dumps({"Owner1/Project": CONFIG})
    monkeypatch.setattr(
        cloud_ci_repair, "get_dynamic_config_fresh", AsyncMock(return_value=raw)
    )
    monkeypatch.setattr(
        cloud_tasks, "get_dynamic_config_fresh", AsyncMock(return_value="")
    )
    issuer = cloud_ci_repair.VerifiedFailure(
        "Owner1/Project",
        SHA,
        "feature/fixture",
        "main",
        "https://github.com/Owner1/Project/pull/12",
        "check_run",
        72,
        61,
        None,
        "app:11",
    )
    verify = Mock(return_value=issuer)
    monkeypatch.setattr(cloud_ci_repair, "_verify_failure", verify)
    async with factory() as db:
        actor = await db.get(TelegramUser, 1)
        actor.role = "admin"
        db.add(failure())
        await db.commit()
    await cloud_ci_repair.admit_pending_ci_repairs()
    commit = "b" * 40
    async with factory() as db:
        task = await db.scalar(select(AgentTeamTask))
        task.status = "pushing"
        db.add(
            AgentCloudPublication(
                task_id=task.id,
                generation=task.resume_count,
                operation_id=task.billing_operation_id,
                commit_sha=commit,
                candidate_pr_number=12,
            )
        )
        await db.commit()
    payload = {
        "action": "completed",
        "repository": {"full_name": "Owner1/Project"},
        "check_run": {
            "id": 99,
            "name": "tests",
            "head_sha": commit,
            "conclusion": "failure",
        },
    }
    await cloud_ci_repair.record_cloud_ci_outcome("check_run", payload)
    await cloud_ci_repair.record_cloud_ci_outcome(
        "check_run",
        {
            **payload,
            "check_run": {**payload["check_run"], "id": 98, "conclusion": "success"},
        },
    )
    await cloud_ci_repair.reconcile_cloud_ci_outcomes()
    verify.assert_called_once()  # Awaiting GitHub write acknowledgement.
    async with factory() as db:
        task = await db.scalar(select(AgentTeamTask))
        task.status = "waiting_ci"
        task.pr_head_sha = commit
        await db.commit()
    await cloud_ci_repair.reconcile_cloud_ci_outcomes()
    async with factory() as db:
        task = await db.scalar(select(AgentTeamTask))
        receipt = await db.get(AgentCloudCIRepair, ("owner1/project", 12))
        assert receipt.observed_event_id == 99
        assert task.status == "waiting_human"
        assert task.current_phase == "ci_failed_after_repair"


def _published_ci_repository(monkeypatch):
    repo = Mock(
        full_name="Owner1/Project", id=24, archived=False, default_branch="main"
    )
    ref_repo = SimpleNamespace(full_name=repo.full_name, id=repo.id)
    pr = SimpleNamespace(
        state="open",
        head=SimpleNamespace(repo=ref_repo, ref="feature/fixture", sha=REPAIR_SHA),
        base=SimpleNamespace(repo=ref_repo, ref="main"),
        html_url="https://github.com/Owner1/Project/pull/12",
    )
    repo.get_pull.return_value = pr
    client = Mock()
    client.get_repo_client.return_value.get_repo.return_value = repo
    monkeypatch.setattr(cloud_ci_repair, "GitHubAppClient", lambda: client)
    task = SimpleNamespace(
        repo_full_name=repo.full_name,
        repo_owner="Owner1",
        repo_name="Project",
        pr_number=12,
        pr_head_sha=REPAIR_SHA,
        base_branch="main",
    )
    return repo, pr, task


@pytest.mark.parametrize(
    ("source", "check", "producer", "conclusion", "identifier", "attempt"),
    [
        ("check_run", "tests", "app:11", "success", 100, None),
        ("check_suite", "suite:trusted", "app:11", "failure", 101, None),
        ("workflow_run", "build", "workflow:44", "success", 102, 2),
        ("workflow_job", "tests", "workflow:44", "timed_out", 103, 2),
        ("status", "status/tests", "status:7", "failure", 104, None),
    ],
)
def test_missing_webhook_checks_only_the_confirmed_producer_on_the_repair_commit(
    monkeypatch, source, check, producer, conclusion, identifier, attempt
):
    repo, pr, task = _published_ci_repository(monkeypatch)
    commit = repo.get_commit.return_value
    app = SimpleNamespace(id=11, slug="trusted")
    check_run = SimpleNamespace(
        id=100,
        app=app,
        check_suite_id=101,
        name="tests",
        status="completed",
        head_sha=REPAIR_SHA,
        conclusion="success",
    )
    suite = SimpleNamespace(
        id=101, app=app, status="completed", head_sha=REPAIR_SHA, conclusion="failure"
    )
    run = Mock(
        id=102,
        workflow_id=44,
        head_sha=REPAIR_SHA,
        head_branch=pr.head.ref,
        repository=pr.base.repo,
        head_repository=pr.head.repo,
        status="completed",
        run_attempt=2,
        conclusion="success" if source == "workflow_run" else "timed_out",
    )
    run.name = "build"
    job = SimpleNamespace(
        id=103,
        run_id=102,
        run_attempt=2,
        name="tests",
        head_sha=REPAIR_SHA,
        status="completed",
        conclusion="timed_out",
    )
    status = SimpleNamespace(
        id=104,
        context="status/tests",
        creator=SimpleNamespace(id=7),
        state="error",
    )
    commit.get_check_runs.return_value = [check_run]
    commit.get_check_suites.return_value = [suite]
    commit.get_statuses.return_value = [status]
    repo.get_check_run.return_value = check_run
    repo.get_check_suite.return_value = suite
    repo.get_workflow.return_value.get_runs.return_value = [run]
    repo.get_workflow_run.return_value = run
    repo.get_workflow_job.return_value = job
    run.jobs.return_value = [job]
    repair = SimpleNamespace(
        pr_number=12,
        head_branch="feature/fixture",
        event_type=source,
        check_name=check,
        producer_key=producer,
        observed_conclusion=None,
    )
    rule = cloud_ci_repair.CIRepairRule.model_validate({**CONFIG, "checks": [check]})
    assert cloud_ci_repair._verify_followup(task, repair, rule) == (
        cloud_ci_repair.CISignal(check, REPAIR_SHA, identifier, conclusion, attempt)
    )
    assert repo.get_pull.call_count == 2  # Revalidate after the discovery listing.
    if source.startswith("workflow"):
        checks = 2 if source == "workflow_run" else 1
        assert repo.get_workflow.call_count == checks
        assert all(call.args == (44,) for call in repo.get_workflow.call_args_list)
        assert repo.get_workflow.return_value.get_runs.call_count == checks
        assert all(
            call.kwargs == {"branch": pr.head.ref, "head_sha": REPAIR_SHA}
            for call in repo.get_workflow.return_value.get_runs.call_args_list
        )
    else:
        assert all(
            call.args == (REPAIR_SHA,) for call in repo.get_commit.call_args_list
        )


def test_followup_refuses_to_use_old_workflow_when_the_latest_is_pending(monkeypatch):
    repo, pr, task = _published_ci_repository(monkeypatch)
    scope = {
        "head_sha": REPAIR_SHA,
        "head_branch": pr.head.ref,
        "repository": pr.base.repo,
        "head_repository": pr.head.repo,
        "workflow_id": 44,
    }
    runs = [
        SimpleNamespace(id=90, status="completed", **scope),
        SimpleNamespace(id=91, status="queued", **scope),
    ]
    repo.get_workflow.return_value.get_runs.return_value = runs
    repair = SimpleNamespace(
        pr_number=12,
        event_type="workflow_run",
        check_name="tests",
        producer_key="workflow:44",
        observed_conclusion=None,
    )
    rule = cloud_ci_repair.CIRepairRule.model_validate(CONFIG)
    assert cloud_ci_repair._verify_followup(task, repair, rule) is None
    repo.get_workflow_run.assert_not_called()


def test_followup_recovers_latest_terminal_workflow_after_a_stale_signed_one(
    monkeypatch,
):
    repo, pr, task = _published_ci_repository(monkeypatch)
    prior = SimpleNamespace(
        id=90,
        workflow_id=44,
        name="tests",
        head_sha=REPAIR_SHA,
        head_branch=pr.head.ref,
        repository=pr.base.repo,
        head_repository=pr.head.repo,
        status="completed",
        conclusion="success",
        run_attempt=1,
    )
    latest = SimpleNamespace(**{**vars(prior), "id": 91, "conclusion": "failure"})
    repo.get_workflow.return_value.get_runs.return_value = [latest, prior]
    repo.get_workflow_run.side_effect = {90: prior, 91: latest}.__getitem__
    repair = SimpleNamespace(
        pr_number=12,
        head_branch=pr.head.ref,
        event_type="workflow_run",
        check_name="tests",
        producer_key="workflow:44",
        observed_event_id=90,
        observed_conclusion="success",
        observed_run_attempt=1,
    )
    rule = cloud_ci_repair.CIRepairRule.model_validate(CONFIG)
    assert cloud_ci_repair._verify_followup(task, repair, rule) == (
        cloud_ci_repair.CISignal("tests", REPAIR_SHA, 91, "failure", 1)
    )


def test_followup_ignores_wrong_producer_and_a_pr_head_changed_during_discovery(
    monkeypatch,
):
    repo, pr, task = _published_ci_repository(monkeypatch)
    check = SimpleNamespace(
        id=100,
        app=SimpleNamespace(id=12),
        name="tests",
        head_sha=REPAIR_SHA,
        status="completed",
        conclusion="success",
    )
    list_checks = repo.get_commit.return_value.get_check_runs
    list_checks.return_value = [check]
    repair = SimpleNamespace(
        pr_number=12,
        event_type="check_run",
        check_name="tests",
        producer_key="app:11",
        observed_conclusion=None,
    )
    rule = cloud_ci_repair.CIRepairRule.model_validate(CONFIG)
    assert cloud_ci_repair._verify_followup(task, repair, rule) is None
    check.app.id = 11

    def advance_head(**_):
        pr.head.sha = "c" * 40
        return [check]

    list_checks.side_effect = advance_head
    assert cloud_ci_repair._verify_followup(task, repair, rule) is None
    repo.get_check_run.assert_not_called()


@pytest_asyncio.fixture
async def waiting_followup(sql_runtime, monkeypatch):
    factory, _, _ = sql_runtime
    clock = Mock(return_value=datetime(2026, 1, 1, tzinfo=UTC))
    monkeypatch.setattr(cloud_ci_repair, "now_utc", clock)
    monkeypatch.setattr(
        cloud_ci_repair,
        "get_dynamic_config_fresh",
        AsyncMock(return_value=json.dumps({"Owner1/Project": CONFIG})),
    )
    monkeypatch.setattr(
        cloud_tasks, "get_dynamic_config_fresh", AsyncMock(return_value="")
    )
    async with factory() as db:
        actor = await db.get(TelegramUser, 1)
        actor.role = "admin"
        db.add(failure())
        await db.commit()
    with monkeypatch.context() as patch:
        patch.setattr(
            cloud_ci_repair,
            "_verify_failure",
            Mock(
                return_value=cloud_ci_repair.VerifiedFailure(
                    "Owner1/Project",
                    SHA,
                    "feature/fixture",
                    "main",
                    "https://github.com/Owner1/Project/pull/12",
                    "check_run",
                    72,
                    61,
                    None,
                    "app:11",
                )
            ),
        )
        await cloud_ci_repair.admit_pending_ci_repairs()
    async with factory() as db:
        task = await db.scalar(select(AgentTeamTask))
        task.status = "waiting_ci"
        task.pr_head_sha = REPAIR_SHA
        task.updated_at = clock()
        db.add(
            AgentCloudPublication(
                task_id=task.id,
                generation=task.resume_count,
                operation_id=task.billing_operation_id,
                commit_sha=REPAIR_SHA,
                candidate_pr_number=12,
            )
        )
        await db.commit()
        return factory, clock, task.id


@pytest.mark.asyncio
async def test_missing_delivery_recovers_the_completed_task_and_persists_evidence(
    waiting_followup,
    monkeypatch,
):
    factory, clock, task_id = waiting_followup
    repo, _, _ = _published_ci_repository(monkeypatch)
    check = SimpleNamespace(
        id=100,
        app=SimpleNamespace(id=11),
        name="tests",
        head_sha=REPAIR_SHA,
        check_suite_id=101,
        status="completed",
        conclusion="success",
    )
    repo.get_check_run.return_value = check
    repo.get_commit.return_value.get_check_runs.return_value = [check]
    clock.return_value += timedelta(minutes=5)
    await cloud_ci_repair.reconcile_cloud_ci_outcomes()
    await cloud_ci_repair.reconcile_cloud_ci_outcomes()
    repo.get_check_run.assert_called_once_with(100)
    async with factory() as db:
        task = await db.get(AgentTeamTask, task_id)
        repair = await db.get(AgentCloudCIRepair, ("owner1/project", 12))
        assert task.status == "completed"
        assert task.completed_at == clock()
        assert repair.observed_event_id == 100
        assert repair.observed_conclusion == "success"
        assert repair.outcome_check_after is None


@pytest.mark.asyncio
async def test_missing_or_pending_outcome_reschedules_then_requests_human_review(
    waiting_followup,
    monkeypatch,
):
    factory, clock, task_id = waiting_followup
    probe = Mock(return_value=None)
    monkeypatch.setattr(cloud_ci_repair, "_verify_followup", probe)
    first_wait = clock()
    clock.return_value += timedelta(minutes=4)
    await cloud_ci_repair.reconcile_cloud_ci_outcomes()
    probe.assert_not_called()
    clock.return_value += timedelta(minutes=1)
    await cloud_ci_repair.reconcile_cloud_ci_outcomes()
    await cloud_ci_repair.reconcile_cloud_ci_outcomes()
    probe.assert_called_once()
    async with factory() as db:
        task = await db.get(AgentTeamTask, task_id)
        repair = await db.get(AgentCloudCIRepair, ("owner1/project", 12))
        assert task.status == "waiting_ci"
        assert repair.outcome_check_after == clock() + timedelta(minutes=15)
    clock.return_value = first_wait + timedelta(hours=24)
    await cloud_ci_repair.reconcile_cloud_ci_outcomes()
    async with factory() as db:
        task = await db.get(AgentTeamTask, task_id)
        assert task.status == "waiting_human"
        assert task.failed_phase == "ci_followup_unconfirmed"
    assert probe.call_count == 2


@pytest.mark.asyncio
async def test_followup_does_not_query_github_after_authorization_is_revoked(
    waiting_followup, monkeypatch
):
    factory, clock, task_id = waiting_followup
    clock.return_value += timedelta(minutes=5)
    monkeypatch.setattr(
        cloud_ci_repair,
        "_authorized_administrator",
        AsyncMock(
            side_effect=cloud_tasks.CloudTaskError(403, "cloud_task_repository_denied")
        ),
    )
    probe = Mock()
    monkeypatch.setattr(cloud_ci_repair, "_verify_followup", probe)
    await cloud_ci_repair.reconcile_cloud_ci_outcomes()
    probe.assert_not_called()
    async with factory() as db:
        task = await db.get(AgentTeamTask, task_id)
        assert task.status == "waiting_human"
        assert task.failed_phase == "ci_followup_unconfirmed"


@pytest.mark.asyncio
async def test_signed_observation_supersedes_a_concurrent_read_lease(
    waiting_followup,
    monkeypatch,
):
    factory, clock, task_id = waiting_followup
    started, release = Event(), Event()

    def find_result(_task, repair, _policy):
        if repair.observed_event_id is not None:
            return cloud_ci_repair.CISignal("tests", REPAIR_SHA, 101, "failure", None)
        started.set()
        assert release.wait(8)
        return cloud_ci_repair.CISignal("tests", REPAIR_SHA, 100, "success", None)

    probe = Mock(side_effect=find_result)
    monkeypatch.setattr(cloud_ci_repair, "_verify_followup", probe)
    clock.return_value += timedelta(minutes=5)
    scanning = asyncio.create_task(cloud_ci_repair.reconcile_cloud_ci_outcomes())
    try:
        assert await asyncio.to_thread(started.wait, 5)
        await cloud_ci_repair.reconcile_cloud_ci_outcomes()
        probe.assert_called_once()  # Another worker respects the durable lease.
        await cloud_ci_repair.record_cloud_ci_outcome(
            "check_run",
            {
                "action": "completed",
                "repository": {"full_name": "Owner1/Project"},
                "check_run": {
                    "id": 101,
                    "name": "tests",
                    "head_sha": REPAIR_SHA,
                    "conclusion": "failure",
                },
            },
        )
    finally:
        release.set()
        await scanning
    async with factory() as db:
        task = await db.get(AgentTeamTask, task_id)
        assert task.status == "waiting_ci"
    await cloud_ci_repair.reconcile_cloud_ci_outcomes()
    async with factory() as db:
        task = await db.get(AgentTeamTask, task_id)
        repair = await db.get(AgentCloudCIRepair, ("owner1/project", 12))
        assert task.status == "waiting_human"
        assert task.failed_phase == "ci_failed_after_repair"
        assert repair.observed_event_id == 101


@pytest.mark.asyncio
async def test_failed_verification_is_audited_and_cannot_produce_a_verified_changeset(
    monkeypatch,
):
    rule = cloud_ci_repair.CIRepairRule.model_validate(CONFIG)
    monkeypatch.setattr(cloud_ci_repair, "TrustedGitRunner", Mock())
    monkeypatch.setattr(
        cloud_ci_repair, "execution_workspace_key", lambda *_: "fixture"
    )
    audit = AsyncMock()
    monkeypatch.setattr(
        cloud_ci_repair.ConversationCheckpointService, "record_control_event", audit
    )
    changes = [SimpleNamespace(path="src/greeting.py", mode="100644")]
    publisher = SimpleNamespace(
        _collect_changes_for_api_commit=AsyncMock(return_value=changes)
    )
    runner = SimpleNamespace(
        execute=AsyncMock(return_value=ExecutionResult(exit_code=1, stdout="1 failed"))
    )
    with pytest.raises(
        cloud_tasks.CloudTaskError, match="ci_repair_verification_failed"
    ):
        await cloud_ci_repair.run_ci_repair_verification(
            SimpleNamespace(id=4), rule, "workspace", object(), runner, publisher, None
        )
    request = runner.execute.await_args.args[0]
    assert request.argv == tuple(CONFIG["test_argv"])
    assert request.network_capability.value == "none"
    assert audit.await_args.args[0]["exit_code"] == 1
