import json
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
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


def test_retired_model_timeout_preserves_legacy_ci_authorization():
    rule = cloud_ci_repair.CIRepairRule.model_validate(CONFIG)
    legacy_rule = cloud_ci_repair.CIRepairRule.model_validate(
        {**CONFIG, "model_timeout_seconds": 120}
    )
    assert legacy_rule.model_dump() == rule.model_dump()
    assert legacy_rule.digest() == rule.digest()
    assert rule.matches_digest(rule.digest())

    for seconds in (30, 120, 1800):
        # Before retirement, non-default timeouts were the final JSON property.
        historical = (
            rule.model_dump_json()[:-1] + f',"model_timeout_seconds":{seconds}}}'
        )
        admitted = sha256(historical.encode()).hexdigest()
        assert rule.matches_digest(admitted)
        different_scope = cloud_ci_repair.CIRepairRule.model_validate(
            {**CONFIG, "allowed_paths": ["src/parser.py"]}
        )
        assert not different_scope.matches_digest(admitted)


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
