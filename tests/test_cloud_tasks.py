"""Cloud admission, ownership and recovery use the persisted Agent carrier."""

import asyncio
import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import func, select

from backend.api.v1.agent import router
from backend.core.ai_protocol.errors import ReviewCancelledError
from backend.core.ai_protocol.models import StopReason, UnifiedStreamEvent
from backend.core.log_sanitizer import sensitive_log_scope
from backend.core.time_service import now_utc
from backend.models.agent_team_models import (
    AgentCloudPublication,
    AgentCloudSubmission,
    AgentTeamSession,
    AgentTeamTask,
    AgentTeamToolCall,
)
from backend.models.billing_models import BillingOperation
from backend.models.service_execution_models import ServiceExecutionOwnership
from backend.models.webhook_execution_models import WebhookExecutionReceipt
from backend.services.agent_team import cloud_publication, cloud_tasks, fullstack_expert
from backend.services.agent_team.codex_approval import _preview, await_approval
from backend.services.agent_team.codex_cloud import (
    CloudCodexOptions,
    CloudCodexSelection,
)
from backend.services.agent_team.conversation_checkpoint import (
    ConversationCheckpointService,
    NativeExecutionAdmission,
    RuntimeBindingConflict,
)
from backend.services.agent_team.lifecycle_hooks import HookConfig, HookFailure
from backend.services.agent_team.manual_dispatch import (
    claim_manual_agent_dispatch,
    manual_dispatch_receipt_id,
)
from backend.services.agent_team.pi_workspace_approval import CloudPiRequest
from backend.services.agent_team.pr_service import PRCreationResult
from backend.services.agent_team.tools.base import ToolContext
from backend.services.agent_team.workspace_service import AgentTeamWorkspaceService
from backend.services.billing_service import BillingService
from backend.services.codex_workspace_approval import (
    CodexApprovalDecision,
    CodexWorkspaceApproval,
    CodexWorkspaceChange,
    CodexWorkspaceEffect,
)
from backend.services.platform_runtime import get_platform_runtime
from backend.services.runtime_catalog import ArtifactIdentity, RuntimePin
from backend.services.service_execution_capacity import ExecutionOwnership
from backend.webui.auth import WEBUI_TOKEN_COOKIE_NAME
from tests.billing_webui_fixtures import pricing_app as pricing_fixture
from tests.test_agent_harness_runtime import call, response
from tests.test_billing_usage_attribution import sql_runtime as runtime_fixture

pricing_app = pricing_fixture
sql_runtime = runtime_fixture


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["passed", "failed", "changed", "unreceipted", "resumed", "drifted"]
)
async def test_native_publication_checks_bind_the_verified_snapshot(
    monkeypatch, tmp_path, case
):
    check = HookConfig(
        id="python-tests", event="before_finish", argv=("python", "-m", "pytest")
    )
    plan = (check,)
    hooks = SimpleNamespace(
        plan=AsyncMock(return_value=plan),
        emit=AsyncMock(
            return_value=(check.id,),
            side_effect=HookFailure("python-tests: hook_command_failed")
            if case == "failed"
            else None,
        ),
    )
    harness = SimpleNamespace(hooks=hooks, close=AsyncMock())
    monkeypatch.setattr(
        cloud_publication, "create_harness_runtime", Mock(return_value=harness)
    )
    seal = AsyncMock()
    monkeypatch.setattr(cloud_publication, "_seal_native_workspace", seal)
    original = cloud_publication._ApiCommitChange(
        "docs/smoke.md", "100644", b"verified"
    )
    drifted = cloud_publication._ApiCommitChange(
        original.path, original.mode, b"modified"
    )
    after = drifted if case == "changed" else original
    before = drifted if case == "drifted" else original
    publisher = SimpleNamespace(
        _collect_changes_for_api_commit=AsyncMock(side_effect=[[before], [after]])
    )
    task = SimpleNamespace(id=19)
    workspace = tmp_path / "owner" / "repo"
    workspace.mkdir(parents=True)
    context = ToolContext(
        str(workspace),
        AgentTeamWorkspaceService(tmp_path),
        execution_runner=SimpleNamespace(workspace_key="fixture-workspace"),
    )
    files = ["other.md"] if case == "unreceipted" else [original.path]
    verify = cloud_publication.verify_native_workspace_before_publication
    if case in {"resumed", "drifted"}:
        recovery = SimpleNamespace(
            workspace_identity="fixture-workspace",
            digest=cloud_publication._workspace_digest([original]),
        )
    else:
        recovery = None
    if case in {"passed", "resumed"}:
        assert await verify(task, publisher, context, files, recovery=recovery) == (
            [original],
            (check.id,),
        )
    elif case in {"unreceipted", "drifted"}:
        with pytest.raises(
            RuntimeBindingConflict,
            match="Git receipts"
            if case == "unreceipted"
            else "changed after checkpointing",
        ):
            await verify(task, publisher, context, files, recovery=recovery)
    else:
        with pytest.raises(
            HookFailure,
            match="changed files" if case == "changed" else "hook_command_failed",
        ):
            await verify(task, publisher, context, files)
    if case in {"unreceipted", "drifted"}:
        hooks.emit.assert_not_awaited()
    else:
        hooks.emit.assert_awaited_once_with(
            "before_finish", context, plan=plan, workspace_locked=True
        )
    if case in {"passed", "failed", "changed"}:
        seal.assert_awaited_once_with(task, [original])
    else:
        seal.assert_not_awaited()
    harness.close.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("same_operation", [True, False])
async def test_native_publication_seals_only_under_its_bound_lease(
    sql_runtime, same_operation
):
    factory, _, _ = sql_runtime
    owner = ExecutionOwnership(
        "fixture-ownership", "fixture-operation", "agent", "fixture-worker", 60
    )
    pin = RuntimePin(
        artifact_id=1,
        admitted_revision=1,
        identity=ArtifactIdentity(
            backend="codex_app_server",
            version="0.170.0",
            protocol="jsonl",
            digest="sha256:" + "a" * 64,
        ),
    )
    task = AgentTeamTask(
        id=7,
        source_type="cloud",
        repo_full_name="owner/repo",
        repo_owner="owner",
        repo_name="repo",
        title="Fixture",
        started_by="owner",
        status="editing",
        workspace_path="/fixture",
        execution_round=1,
        billing_operation_id=owner.operation_id,
        ai_config_snapshot=json.dumps({"pin": pin.model_dump(mode="json")}),
    )
    async with factory() as db:
        db.add(task)
        db.add(
            AgentTeamSession(id=10, task_id=7, iteration_number=1, role_name="agent")
        )
        db.add(
            ServiceExecutionOwnership(
                token=owner.token,
                operation_id=owner.operation_id,
                feature="agent",
                owner_id=owner.owner_id,
                state="running",
                expires_at=now_utc() + timedelta(minutes=1),
            )
        )
        await db.commit()
    checkpoint = ConversationCheckpointService(
        7, native_admission=NativeExecutionAdmission(1, 0, "/fixture", False, owner)
    )
    await checkpoint.bind_native_turn(
        10,
        pin,
        "fixture-workspace",
        native_session_id="fixture_thread",
        native_turn_id="fixture_turn",
    )
    change = cloud_publication._ApiCommitChange("docs/smoke.md", "100644", b"verified")
    async with factory() as db:
        task = await db.get(AgentTeamTask, 7)
        task.status = "validating"
        task.iteration_count = 1
        session = await db.get(AgentTeamSession, 10)
        session.status = "completed"
        session.result_payload = json.dumps(
            {
                "success": True,
                "outcome": "success",
                "summary": "Updated docs",
                "modified_files": [change.path],
                "risk_level": "low",
                "test_result": "",
                "tool_calls_count": 1,
                "prompt_tokens": 100,
                "completion_tokens": 20,
            }
        )
        if not same_operation:
            lease = await db.get(ServiceExecutionOwnership, owner.token)
            lease.operation_id = "other-operation"
        await db.commit()

    if same_operation:
        await cloud_publication._seal_native_workspace(task, [change])
    else:
        with pytest.raises(RuntimeBindingConflict, match="does not match the task"):
            await cloud_publication._seal_native_workspace(task, [change])

    async with factory() as db:
        session = await db.get(AgentTeamSession, 10)
        digest = json.loads(session.result_payload).get("workspace_digest")
        assert digest == (
            cloud_publication._workspace_digest([change]) if same_operation else None
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("execution_round", "generation", "matches"),
    [(1, 0, True), (2, 1, True), (3, 2, True), (3, 1, False), (1, 1, False)],
)
async def test_native_validation_accepts_only_successive_fenced_continuation_rounds(
    monkeypatch, execution_round, generation, matches
):
    pin = {"artifact_id": 1}
    binding = {
        "backend": "codex_app_server",
        "operation_id": "operation",
        "execution_round": 1,
        "resume_count": 0,
        "runtime_pin": pin,
        "checkpoint_session_id": 30,
    }
    monkeypatch.setattr(
        ConversationCheckpointService,
        "_load_runtime_binding",
        AsyncMock(return_value=binding),
    )
    task = SimpleNamespace(
        id=2,
        billing_operation_id="operation",
        execution_round=execution_round,
        resume_count=generation,
        ai_config_snapshot=json.dumps({"pin": pin}),
        iteration_count=1,
    )
    row = SimpleNamespace(
        task_id=2,
        role_name="agent",
        status="completed",
        iteration_number=1,
        result_payload=json.dumps(
            {
                "success": True,
                "outcome": "success",
                "summary": "Updated docs",
                "modified_files": ["docs/smoke.md"],
                "risk_level": "medium",
                "test_result": "",
                "tool_calls_count": 1,
                "prompt_tokens": 100,
                "completion_tokens": 20,
            }
        ),
    )
    db = SimpleNamespace(get=AsyncMock(return_value=row))
    recovered = await cloud_publication._completed_native_session(db, task)
    assert (recovered is not None) is matches


def test_hidden_native_command_preview_cannot_be_approved():
    secret = "fixture-opaque-value"
    native = CodexWorkspaceApproval(
        "thread",
        "turn",
        1,
        CodexWorkspaceEffect(
            "commandExecution",
            "command",
            cwd="/workspace/docs",
            command=f"printf {secret}",
        ),
        None,
        (CodexApprovalDecision.ACCEPT, CodexApprovalDecision.CANCEL),
    )
    with sensitive_log_scope(secret):
        preview = _preview(native)
    assert preview.limited_preview and preview.command.cwd == "docs"
    assert secret not in preview.model_dump_json()
    assert preview.decisions == (CodexApprovalDecision.CANCEL,)


@pytest.mark.asyncio
@pytest.mark.parametrize("revoke_lease", [False, True])
@pytest.mark.parametrize("command", [False, True], ids=["file", "command"])
async def test_native_workspace_approval_requires_owner_csrf_and_the_current_lease(
    pricing_app,
    revoke_lease,
    command,
):
    app, factory, csrf = pricing_app
    app.include_router(router, prefix="/api/v1")
    owner = ExecutionOwnership(
        "fixture-ownership", "fixture-operation", "agent", "fixture-worker", 60
    )
    async with factory() as db:
        for task_id, started_by in ((7, "Owner1"), (8, "another-user")):
            db.add(
                AgentTeamTask(
                    id=task_id,
                    source_type="cloud",
                    repo_full_name="owner/repo",
                    repo_owner="owner",
                    repo_name="repo",
                    title="Fixture",
                    started_by=started_by,
                    status="editing",
                    workspace_path="/fixture",
                    execution_round=1,
                    billing_operation_id=owner.operation_id
                    if task_id == 7
                    else "other-operation",
                )
            )
        db.add(
            AgentTeamSession(id=10, task_id=7, iteration_number=1, role_name="agent")
        )
        db.add(
            ServiceExecutionOwnership(
                token=owner.token,
                operation_id=owner.operation_id,
                feature="agent",
                owner_id=owner.owner_id,
                user_id=1,
                state="running",
                expires_at=now_utc() + timedelta(minutes=1),
            )
        )
        await db.commit()
    checkpoint = ConversationCheckpointService(
        7,
        native_admission=NativeExecutionAdmission(1, 0, "/fixture", False, owner),
    )
    pin = RuntimePin(
        artifact_id=1,
        admitted_revision=1,
        identity=ArtifactIdentity(
            backend="codex_app_server",
            version="0.170.0",
            protocol="jsonl",
            digest="sha256:" + "a" * 64,
        ),
    )
    await checkpoint.bind_native_turn(
        10,
        pin,
        "fixture-workspace",
        native_session_id="fixture_thread",
        native_turn_id="fixture_turn",
    )
    if command:
        effect = CodexWorkspaceEffect(
            "commandExecution", "fixture_command", cwd="/workspace/docs", command="pwd"
        )
    else:
        effect = CodexWorkspaceEffect(
            "fileChange",
            "fixture_patch",
            changes=(
                CodexWorkspaceChange(
                    "/workspace/README.md", "update", "+A documentation note\n"
                ),
            ),
        )
    native = CodexWorkspaceApproval(
        "fixture_thread",
        "fixture_turn",
        1,
        effect,
        None,
        (CodexApprovalDecision.ACCEPT, CodexApprovalDecision.DECLINE),
    )
    if command:
        with pytest.raises(ReviewCancelledError, match="outside the active task"):
            await await_approval(checkpoint, 10, native, AsyncMock(return_value=True))

    async def receive_decision():
        try:
            return await await_approval(
                checkpoint,
                10,
                native,
                AsyncMock(return_value=True),
                command_allowed=AsyncMock(return_value=True) if command else None,
            )
        except ReviewCancelledError:
            if not revoke_lease:
                raise
            return None

    async with (
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            cookies={WEBUI_TOKEN_COOKIE_NAME: "isolated"},
            headers={"x-test-role": "user"},
        ) as client,
        asyncio.timeout(10),
        asyncio.TaskGroup() as group,
    ):
        waiting = group.create_task(receive_decision())
        base = "/api/v1/agent/tasks"
        path = f"{base}/7/codex-approval"
        while True:
            reply = await client.get(path)
            reply.raise_for_status()
            if approval := reply.json()["pending"]:
                break
            await asyncio.sleep(0.01)
        assert approval["command"] == (
            {"cwd": "docs", "command": "pwd"} if command else None
        )
        assert approval["files"] == (
            []
            if command
            else [
                {
                    "path": "README.md",
                    "kind": "update",
                    "move_path": None,
                    "diff": "+A documentation note\n",
                }
            ]
        )
        assert owner.token not in reply.text and "fixture_thread" not in reply.text
        assert (await client.get(f"{base}/8/codex-approval")).status_code == 404
        accept = {"decision": "accept"}
        url = f"{path}/{approval['id']}"
        headers = {"X-CSRF-Token": csrf}
        assert (await client.post(url, json=accept)).status_code == 422
        assert (
            await client.post(url, json=accept, headers={"X-CSRF-Token": "invalid"})
        ).status_code == 403
        assert (
            await client.post(
                f"{base}/8/codex-approval/{approval['id']}",
                json=accept,
                headers=headers,
            )
        ).status_code == 404
        if revoke_lease:
            async with factory() as db:
                lease = await db.get(ServiceExecutionOwnership, owner.token)
                lease.expires_at = now_utc() - timedelta(seconds=1)
                await db.commit()
            assert (await client.get(path)).json()["pending"] is None
            assert (
                await client.post(url, json=accept, headers=headers)
            ).status_code == 409
        else:
            assert (
                await client.post(url, json=accept, headers=headers)
            ).status_code == 204
            assert (
                await client.post(url, json=accept, headers=headers)
            ).status_code == 204
            assert (
                await client.post(url, json={"decision": "decline"}, headers=headers)
            ).status_code == 409
            assert (await client.get(path)).json()["pending"] is None
    assert waiting.result() is (None if revoke_lease else CodexApprovalDecision.ACCEPT)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "verdict", "decision", "writes"),
    [
        ("auto", "allow", None, True),
        ("auto", "security_boundary", "decline", False),
        ("auto", "explicit_authorization", "accept", True),
        ("auto", "inconclusive", None, False),
        ("ask", None, "accept", True),
        ("bypass", None, None, True),
    ],
)
async def test_pi_native_workspace_review_executes_only_admitted_effects(
    pricing_app, monkeypatch, tmp_path, mode, verdict, decision, writes
):
    if not get_platform_runtime().available():
        pytest.skip("Pinned Pi runtime is unavailable")
    app, factory, csrf = pricing_app
    app.include_router(router, prefix="/api/v1")
    workspace = tmp_path / "owner" / "repo" / "task"
    workspace.mkdir(parents=True)
    owner = ExecutionOwnership("pi-lease", "pi-operation", "agent", "pi-worker", 60)
    selection = CloudPiRequest(approval_mode=mode)
    async with factory() as db:
        db.add(
            AgentTeamTask(
                id=7,
                source_type="cloud",
                repo_full_name="owner/repo",
                repo_owner="owner",
                repo_name="repo",
                title="Update docs",
                summary="Create docs-note.md.",
                status="editing",
                started_by="Owner1",
                workspace_path=str(workspace),
                execution_round=1,
                billing_operation_id=owner.operation_id,
                ai_config_snapshot=selection.model_dump_json(),
            )
        )
        db.add(
            ServiceExecutionOwnership(
                token=owner.token,
                operation_id=owner.operation_id,
                feature="agent",
                owner_id=owner.owner_id,
                user_id=1,
                state="running",
                expires_at=now_utc() + timedelta(minutes=1),
            )
        )
        await db.commit()
    monkeypatch.setattr("backend.webui.sse.publish_event", AsyncMock())
    monkeypatch.setattr(
        cloud_tasks, "require_cloud_task_scope", AsyncMock(return_value="")
    )

    async def review_stream(messages, **kwargs):
        assert kwargs["role"] == "agent_team" and "tools" not in kwargs
        assert json.loads(messages[-1]["content"]) == {
            "repository": "owner/repo",
            "action": "write_file",
            "arguments": {"file_path": "docs-note.md", "content": "A fixture note.\n"},
            "user_requests": ["Create docs-note.md."],
        }

        async def events():
            yield UnifiedStreamEvent(type="text_delta", text=verdict)
            yield UnifiedStreamEvent(type="done", stop_reason=StopReason.END_TURN)

        return events()

    terminal = call("finish_task", "finish", summary="Finished")
    write = call(
        "write_file", "write", file_path="docs-note.md", content="A fixture note.\n"
    )
    reviewer = AsyncMock(side_effect=review_stream)
    planner = SimpleNamespace(
        resolve_role_primary_candidate=AsyncMock(return_value=None),
        call_with_retry=AsyncMock(
            side_effect=[
                response(calls=[write]),
                response(calls=[terminal]),
            ]
        ),
        stream_with_retry=reviewer,
    )
    monkeypatch.setattr(
        fullstack_expert,
        "create_agent_team_client",
        AsyncMock(
            return_value=(planner, SimpleNamespace(agent_role="agent_team")),
        ),
    )
    checkpoint = ConversationCheckpointService(
        7,
        native_admission=NativeExecutionAdmission(1, 0, str(workspace), False, owner),
    )
    session = await checkpoint.create_session(1, "agent")
    agent = fullstack_expert.FullStackExpertAgent(
        workspace,
        AgentTeamWorkspaceService(tmp_path),
        checkpoint,
        session.id,
    )
    path = workspace / "docs-note.md"
    endpoint = "/api/v1/agent/tasks/7/pi-approval"
    async with (
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            cookies={WEBUI_TOKEN_COOKIE_NAME: "isolated"},
            headers={"x-test-role": "user"},
        ) as client,
        asyncio.timeout(20),
        asyncio.TaskGroup() as group,
    ):
        running = group.create_task(
            agent.execute(
                "Update docs",
                "Create docs-note.md.",
                source_type="cloud",
                approval_mode=mode,
            )
        )
        if decision is not None:
            while not running.done():
                result = await client.get(endpoint)
                result.raise_for_status()
                if pending := result.json()["pending"]:
                    break
                await asyncio.sleep(0.025)
            else:
                pytest.fail("Pi did not wait for the required approval")
            assert not path.exists()
            assert pending["tool"]["reason"] == verdict
            assert pending["tool"]["name"] == "write_file"
            assert (
                await client.post(
                    f"{endpoint}/{pending['id']}",
                    json={"decision": decision},
                    headers={"X-CSRF-Token": csrf},
                )
            ).status_code == 204
    assert running.result().success
    assert path.exists() is writes
    assert reviewer.await_count == (mode == "auto")
    if writes:
        assert path.read_text() == "A fixture note.\n"
    async with factory() as db:
        approval_count = await db.scalar(
            select(func.count())
            .select_from(AgentTeamToolCall)
            .where(AgentTeamToolCall.name == "pi_tool_approval")
        )
        assert approval_count == (decision is not None)


@pytest.fixture
def source(monkeypatch):
    target = cloud_tasks.CloudSource(
        "Owner1/Project", "main", "a" * 40, "Issue evidence"
    )
    load = Mock(return_value=target)
    monkeypatch.setattr(cloud_tasks, "_load_source", load)
    monkeypatch.setattr(
        cloud_tasks, "get_dynamic_config_fresh", AsyncMock(return_value="")
    )
    monkeypatch.setattr(
        "backend.services.telegram_service.is_payment_enabled",
        AsyncMock(return_value=False),
    )
    return load


@pytest.mark.asyncio
@pytest.mark.parametrize("native_selection", [False, True])
async def test_cloud_submission_replays_without_a_second_task_or_charge(
    pricing_app, source, native_selection
):
    app, factory, csrf = pricing_app
    app.include_router(router, prefix="/api/v1")
    async with factory() as db:
        await BillingService(db).grant(1, "20", "cloud-task-funding")
        await db.commit()
    body = {
        "request_id": str(uuid4()),
        "repo_full_name": "Owner1/Project",
        "issue_number": 5,
        "goal": "Repair the parser's handling of empty input.",
        "base_branch": "main",
    }
    selection = None
    if native_selection:
        body["runtime"] = {"backend": "codex_app_server", "approval_mode": "bypass"}
        selection = CloudCodexSelection(
            **body["runtime"],
            pin=RuntimePin(
                artifact_id=1,
                identity=ArtifactIdentity(
                    backend="codex_app_server",
                    version="0.170.0",
                    protocol="jsonl",
                    digest="sha256:" + "a" * 64,
                ),
                admitted_revision=2,
            ),
            model_route_id="c" * 64,
        )
        app.state.cloud_codex_runtime = SimpleNamespace(
            admit=AsyncMock(return_value=selection),
            options=AsyncMock(
                return_value=CloudCodexOptions(
                    version=selection.pin.identity.version,
                    approval_modes=["auto", "bypass"],
                )
            ),
        )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        cookies={WEBUI_TOKEN_COOKIE_NAME: "isolated"},
    ) as client:
        path = "/api/v1/agent/cloud-tasks"
        options = await client.get(f"{path}/runtime-options")
        assert options.status_code == 200
        assert options.json()["codex"] == (
            {
                "version": "0.170.0",
                "approval_modes": ["auto", "bypass"],
                "commands": False,
            }
            if native_selection
            else None
        )
        rejected = await client.post(
            path, json=body, headers={"X-CSRF-Token": "invalid"}
        )
        assert rejected.status_code == 403
        headers = {"X-CSRF-Token": csrf}
        first = await client.post(path, json=body, headers=headers)
        repeated = await client.post(path, json=body, headers=headers)
        different_intent = (
            {"runtime": {**body["runtime"], "approval_mode": "auto"}}
            if native_selection
            else {"goal": "Change the other file."}
        )
        conflicted = await client.post(
            path, json={**body, **different_intent}, headers=headers
        )

    assert first.status_code == repeated.status_code == 202
    assert first.json() == repeated.json()
    assert conflicted.status_code == 409
    if native_selection:
        app.state.cloud_codex_runtime.admit.assert_awaited_once()
    source.assert_called_once_with("Owner1/Project", "main", 5)
    async with factory() as db:
        task = await db.get(AgentTeamTask, first.json()["task_id"])
        assert task.status == "queued"
        assert task.started_by == "owner1"
        assert task.base_commit_sha == "a" * 40
        assert task.source_issue_number == 5
        assert (
            CloudCodexSelection.model_validate_json(task.ai_config_snapshot)
            if task.ai_config_snapshot
            else None
        ) == selection
        assert await db.scalar(select(func.count()).select_from(BillingOperation)) == 1
        submission = await db.scalar(select(AgentCloudSubmission))
        assert submission.reference_context == "Issue evidence"
        receipt = await db.get(
            WebhookExecutionReceipt,
            manual_dispatch_receipt_id(task.billing_operation_id),
        )
        assert receipt.status == "retryable"
        assert receipt.source["task_id"] == task.id


@pytest.mark.asyncio
async def test_cloud_dispatch_recovers_only_prestart_and_never_replays_unknown_publish(
    sql_runtime, source
):
    factory, _, _ = sql_runtime
    async with factory() as db:
        await BillingService(db).grant(1, "20", "cloud-recovery-funding")
        await db.commit()
        task_id = await cloud_tasks.create_cloud_task(
            db,
            {"user_id": 1},
            request_id=uuid4(),
            repo_full_name="Owner1/Project",
            goal="Fix an issue",
        )
        task = await db.get(AgentTeamTask, task_id)
        receipt_id = manual_dispatch_receipt_id(task.billing_operation_id)
        first = await claim_manual_agent_dispatch(db, receipt_id, task_id)
        assert first is not None
        current = now_utc()
        receipt = await db.get(WebhookExecutionReceipt, receipt_id)
        receipt.updated_at = current - timedelta(minutes=10)
        await db.commit()

    async with factory() as db:
        batch, interrupted = await cloud_tasks.recover_cloud_dispatch_candidates(
            db, now=current
        )
        assert batch == [(receipt_id, task_id)]
        assert interrupted == []
        second = await claim_manual_agent_dispatch(db, receipt_id, task_id)
        assert second is not None and second.owner_token != first.owner_token
        receipt = await db.get(WebhookExecutionReceipt, receipt_id)
        receipt.status = "processing"
        receipt.updated_at = current - timedelta(minutes=10)
        task = await db.get(AgentTeamTask, task_id)
        task.status = "pushing"
        await db.commit()

    async with factory() as db:
        batch, interrupted = await cloud_tasks.recover_cloud_dispatch_candidates(
            db, now=current
        )
        assert batch == []
        assert interrupted == [(second.operation_id, "failed")]
        task = await db.get(AgentTeamTask, task_id)
        assert task.status == "failed"
        assert task.failed_phase == "publication_unknown"
        with pytest.raises(
            cloud_tasks.CloudTaskError, match="cloud_task_cannot_continue"
        ):
            await cloud_tasks.continue_cloud_task(db, task, {"user_id": 1})


@pytest.mark.asyncio
async def test_pause_then_continue_creates_new_receipt_for_same_checkpoint(
    sql_runtime, source
):
    factory, _, _ = sql_runtime
    user = {"user_id": 1, "sub": "owner1", "role": "user"}
    async with factory() as db:
        await BillingService(db).grant(1, "20", "cloud-pause-funding")
        await db.commit()
        task_id = await cloud_tasks.create_cloud_task(
            db,
            user,
            request_id=uuid4(),
            repo_full_name="Owner1/Project",
            goal="Update test fixtures",
        )
        task = await db.get(AgentTeamTask, task_id)
        task.workspace_path = "workspace"
        task.branch_name = "sakura-agent/task-1-manual"
        previous_operation_id = task.billing_operation_id
        db.add(
            AgentTeamSession(task_id=task_id, iteration_number=1, role_name="fullstack")
        )
        await db.commit()
    async with factory() as db:
        await cloud_tasks.pause_cloud_task(db, task_id, user)
    async with factory() as db:
        task = await db.get(AgentTeamTask, task_id)
        assert task.status == "paused"
        assert (
            await db.get(BillingOperation, previous_operation_id)
        ).outcome == "cancelled"
        await cloud_tasks.continue_cloud_task(db, task, user)
        assert task.status == "queued"
        assert task.resume_count == 1
        assert task.billing_operation_id == previous_operation_id
        receipt = await db.get(
            WebhookExecutionReceipt,
            manual_dispatch_receipt_id(task.billing_operation_id, 1),
        )
        assert receipt.status == "retryable"
        assert receipt.source["resume"] is True
        old = await claim_manual_agent_dispatch(
            db, manual_dispatch_receipt_id(task.billing_operation_id), task.id
        )
        assert old is None


@pytest.mark.asyncio
@pytest.mark.parametrize("has_proof", [False, True])
async def test_waiting_native_validation_can_resume_only_with_its_original_proof(
    sql_runtime, source, monkeypatch, has_proof
):
    factory, _, _ = sql_runtime
    user = {"user_id": 1, "sub": "owner1", "role": "user"}
    proof = AsyncMock(return_value=object() if has_proof else None)
    monkeypatch.setattr(cloud_publication, "load_native_validation_checkpoint", proof)
    async with factory() as db:
        billing = BillingService(db)
        await billing.grant(1, "20", "cloud-validation-funding")
        await db.commit()
        task_id = await cloud_tasks.create_cloud_task(
            db,
            user,
            request_id=uuid4(),
            repo_full_name="Owner1/Project",
            goal="Check docs",
        )
        task = await db.get(AgentTeamTask, task_id)
        operation_id = task.billing_operation_id
        task.ai_config_snapshot = "{}"
        task.status = "waiting_human"
        task.current_phase = "waiting_human"
        task.failed_phase = "validating"
        await billing.finish_operation(operation_id, "completed")
        await db.commit()
        if not has_proof:
            with pytest.raises(
                cloud_tasks.CloudTaskError, match="cloud_task_cannot_continue"
            ):
                await cloud_tasks.continue_cloud_task(db, task, user)
            assert task.status == "waiting_human"
            return
        await cloud_tasks.continue_cloud_task(db, task, user)
        assert task.status == "queued" and task.current_phase == "resuming_validation"
        assert task.billing_operation_id == operation_id and task.resume_count == 1
        receipt = await db.get(
            WebhookExecutionReceipt, manual_dispatch_receipt_id(operation_id, 1)
        )
        assert receipt.source["resume"] is True


@pytest.mark.asyncio
async def test_expired_editing_execution_automatically_resumes_same_billing_operation(
    sql_runtime, source
):
    factory, _, _ = sql_runtime
    async with factory() as db:
        await BillingService(db).grant(1, "20", "cloud-restart-funding")
        await db.commit()
        task_id = await cloud_tasks.create_cloud_task(
            db,
            {"user_id": 1},
            request_id=uuid4(),
            repo_full_name="Owner1/Project",
            goal="Recover an interrupted change",
        )
        task = await db.get(AgentTeamTask, task_id)
        operation_id = task.billing_operation_id
        receipt_id = manual_dispatch_receipt_id(operation_id)
        receipt = await db.get(WebhookExecutionReceipt, receipt_id)
        task.status = "editing"
        task.workspace_path = "workspace"
        task.branch_name = "sakura-agent/task-1-manual"
        receipt.status = "processing"
        now = now_utc()
        receipt.updated_at = now - timedelta(minutes=10)
        db.add(AgentTeamSession(task_id=task_id, iteration_number=1, role_name="agent"))
        await db.commit()
    async with factory() as db:
        assert await cloud_tasks.recover_cloud_dispatch_candidates(db, now=now) == (
            [],
            [(operation_id, "cancelled")],
        )
    await cloud_tasks._finish_interrupted_operation(operation_id, "cancelled")
    await cloud_tasks.resume_interrupted_cloud_tasks()
    async with factory() as db:
        task = await db.get(AgentTeamTask, task_id)
        assert task.status == "queued"
        assert task.current_phase == "resuming"
        assert task.billing_operation_id == operation_id
        assert task.resume_count == 1
        assert (
            await db.get(
                WebhookExecutionReceipt, manual_dispatch_receipt_id(operation_id, 1)
            )
        ).source["resume"]


def test_verified_cloud_draft_opens_with_the_actual_changes():
    task = AgentTeamTask(
        id=2,
        source_type="cloud",
        source_issue_number=26,
        title="Run tests and open a draft PR after checking the workspace",
        summary="I'll start by inspecting the workspace.",
        base_commit_sha="a" * 40,
        resume_count=2,
    )
    changes = [
        cloud_publication._ApiCommitChange(
            "docs/cloud-task-smoke.md", "100644", b"docs"
        )
    ]

    draft = cloud_publication.build_verified_cloud_draft(
        task, cloud_publication.AgentTeamPRService(), changes, ("codex-issue26-pytest",)
    )

    assert draft.title == "Update docs/cloud-task-smoke.md"
    assert draft.body.startswith("## Summary\n\n- Update `docs/cloud-task-smoke.md`.")
    assert "inspecting the workspace" not in draft.body
    assert "Verified workspace checks passed: `codex-issue26-pytest`." in draft.body
    assert "\n\nRefs #26\n\n<!-- sakura-cloud-task:2:2 -->" in draft.body


@pytest.mark.asyncio
@pytest.mark.parametrize("draft_state", ["existing", "prepared", "branch_only"])
async def test_publication_reconciliation_preserves_the_verified_draft(
    sql_runtime, source, monkeypatch, draft_state
):
    factory, _, _ = sql_runtime
    async with factory() as db:
        await BillingService(db).grant(1, "20", "cloud-publication-funding")
        await db.commit()
        task_id = await cloud_tasks.create_cloud_task(
            db,
            {"user_id": 1},
            request_id=uuid4(),
            repo_full_name="Owner1/Project",
            issue_number=26,
            goal="Recover a GitHub draft acknowledgement",
        )
        task = await db.get(AgentTeamTask, task_id)
        task.status = "pushing"
        task.branch_name = "sakura-agent/task-1-manual"
        await db.commit()
    sha = "b" * 40
    marker = cloud_publication.cloud_publication_marker(task)
    prepared_body = f"## Summary\n\nDocument the test command.\n\nRefs #26\n\n{marker}"
    draft = cloud_publication.CloudDraft("Test draft", prepared_body)
    await cloud_publication.record_cloud_reference_intent(
        task, sha, draft=draft if draft_state == "prepared" else None
    )
    if draft_state == "existing":
        await cloud_publication.record_cloud_draft_intent(
            task, sha, "Test draft", prepared_body
        )
    async with factory() as db:
        task = await db.get(AgentTeamTask, task_id)
        task.status = "failed"
        task.failed_phase = "publication_unknown"
        await db.commit()
    result = PRCreationResult(
        14, "https://github.com/Owner1/Project/pull/14", sha, task.branch_name, sha
    )
    observed = Mock(return_value=(True, result if draft_state == "existing" else None))
    monkeypatch.setattr(cloud_publication, "_inspect_remote_publication", observed)
    capability = AsyncMock()
    monkeypatch.setattr(
        "backend.workers.agent_team_worker.get_worker",
        lambda: SimpleNamespace(_require_control_capability=capability),
    )
    create = AsyncMock(return_value=result)
    monkeypatch.setattr(
        cloud_publication.AgentTeamPRService, "create_pull_request", create
    )
    await cloud_publication.reconcile_cloud_publications()
    await cloud_publication.reconcile_cloud_publications()
    observed.assert_called_once()
    if draft_state == "existing":
        create.assert_not_awaited()
        capability.assert_not_awaited()
    else:
        create.assert_awaited_once()
        capability.assert_awaited_once_with(task_id, "github", ("github.write",))
        owner, repository, title, body, head, base = create.await_args.args
        assert (owner, repository, head, base) == (
            "Owner1",
            "Project",
            task.branch_name,
            "main",
        )
        assert create.await_args.kwargs == {"draft": True, "expected_head_sha": sha}
        if draft_state == "prepared":
            assert (title, body) == ("Test draft", prepared_body)
        else:
            assert body.startswith(
                "## Summary\n\nRecover a GitHub draft acknowledgement"
            )
            assert f"\n\nRefs #26\n\n{marker}" in body
    async with factory() as db:
        task = await db.get(AgentTeamTask, task_id)
        proof = await db.get(AgentCloudPublication, task_id)
        assert task.status == "completed"
        assert task.pr_head_sha == proof.commit_sha == sha
        assert task.pr_number == 14
        assert proof.reconciliation_attempts == 1
