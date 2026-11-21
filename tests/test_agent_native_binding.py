import asyncio
import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.models import database
from backend.models.agent_team_models import (
    AgentTeamMessage,
    AgentTeamSession,
    AgentTeamSubagent,
    AgentTeamTask,
    AgentTeamToolCall,
    AgentTeamUsage,
    AgentTeamUserPrompt,
)
from backend.models.service_execution_models import ServiceExecutionOwnership
from backend.services.agent_team.codex_guidance import deliver_guidance
from backend.services.agent_team.conversation_checkpoint import (
    ConversationCheckpointService,
    NativeExecutionAdmission,
    RuntimeBindingConflict,
)
from backend.services.agent_team.fullstack_expert import FullStackExpertAgent
from backend.services.agent_team.workspace_service import AgentTeamWorkspaceService
from backend.services.runtime_catalog import ArtifactIdentity, RuntimePin
from backend.services.service_execution_capacity import ExecutionOwnership

PI = {"type": "runtime_verified", "backend": "pi", "version": "1.5.2", "protocol": 1}


@pytest_asyncio.fixture
async def binding_db(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'binding.sqlite'}")
    tables = [
        AgentTeamTask,
        AgentTeamSession,
        AgentTeamSubagent,
        AgentTeamMessage,
        AgentTeamToolCall,
        AgentTeamUsage,
        AgentTeamUserPrompt,
        ServiceExecutionOwnership,
        database.AppConfig,
    ]
    async with engine.begin() as connection:
        await connection.run_sync(
            lambda sync: database.Base.metadata.create_all(
                sync, tables=[model.__table__ for model in tables]
            )
        )
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(database, "async_session", sessions)
    workspace = tmp_path / "worktree"
    workspace.mkdir()
    async with sessions() as db:
        db.add(
            AgentTeamTask(
                id=1,
                source_type="cloud",
                repo_full_name="owner/project",
                repo_owner="owner",
                repo_name="project",
                title="fixture",
                status="editing",
                billing_operation_id="operation",
                execution_round=2,
                workspace_path=str(workspace),
                resume_count=0,
            )
        )
        db.add(AgentTeamSession(id=1, task_id=1, iteration_number=1, role_name="agent"))
        for token in ("first", "second"):
            db.add(
                ServiceExecutionOwnership(
                    token=token,
                    operation_id="operation",
                    feature="agent",
                    owner_id=token,
                    state="running",
                    expires_at=database.utc_now() + timedelta(minutes=5),
                )
            )
        await db.commit()
    yield sessions, workspace
    await engine.dispose()


def checkpoint(
    workspace, token="first", *, execution_round=2, resume_count=0, fresh=False
):
    return ConversationCheckpointService(
        1,
        native_admission=NativeExecutionAdmission(
            execution_round,
            resume_count,
            str(workspace),
            fresh,
            ExecutionOwnership(token, "operation", "agent", token, 300),
        ),
    )


async def read_binding(sessions):
    async with sessions() as db:
        control = await db.scalar(
            select(AgentTeamSession).where(
                AgentTeamSession.role_name == "harness_control"
            )
        )
        if control is None:
            return None, []
        rows = (
            await db.scalars(
                select(AgentTeamMessage)
                .where(AgentTeamMessage.session_id == control.id)
                .order_by(AgentTeamMessage.seq)
            )
        ).all()
        return json.loads(control.result_payload) if control.result_payload else None, [
            json.loads(row.message_json)["metadata"]["harness_event"] for row in rows
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize("acknowledged", [False, True])
async def test_codex_guidance_is_checkpointed_only_after_native_ack(
    binding_db, acknowledged
):
    factory, workspace = binding_db
    service = checkpoint(workspace)
    pin = RuntimePin(
        artifact_id=1,
        admitted_revision=1,
        identity=ArtifactIdentity(
            backend="codex_app_server",
            protocol="jsonl",
            version="0.170.0",
            digest="sha256:" + "a" * 64,
        ),
    )
    await service.bind_native_turn(
        1,
        pin,
        "current-workspace",
        native_session_id="thread_current",
        native_turn_id="turn_current",
    )
    async with factory() as db:
        db.add(
            AgentTeamUserPrompt(id=1, task_id=1, content="Keep the original heading.")
        )
        await db.commit()

    native = SimpleNamespace(workspace_turn_active=True, workspace_can_steer=True)

    async def send(text, message_id):
        assert text == "Keep the original heading." and len(message_id) == 32
        async with factory() as db:
            assert (await db.get(AgentTeamUserPrompt, 1)).status == "sending"
        native.workspace_turn_active = False
        return acknowledged

    native.steer_workspace_turn = AsyncMock(side_effect=send)
    await deliver_guidance(
        service,
        1,
        native,
        "thread_current",
        "turn_current",
        AsyncMock(return_value=True),
    )
    async with factory() as db:
        prompt = await db.get(AgentTeamUserPrompt, 1)
        assert prompt.status == ("consumed" if acknowledged else "unconfirmed")
        message = await db.scalar(
            select(AgentTeamMessage).where(AgentTeamMessage.session_id == 1)
        )
        if acknowledged:
            assert json.loads(message.message_json)["metadata"]["guidance_ids"] == [1]
        else:
            assert message is None
    native.workspace_turn_active = True
    await deliver_guidance(
        service,
        1,
        native,
        "thread_current",
        "turn_current",
        AsyncMock(side_effect=[True, False]),
    )
    native.steer_workspace_turn.assert_awaited_once()


@pytest.mark.asyncio
async def test_first_handshake_binds_existing_control_record_once(binding_db):
    sessions, workspace = binding_db
    service = checkpoint(workspace)
    await service.record_control_event({"kind": "legacy_capability_audit"})
    await service.bind_verified_runtime(1, PI, "workspace-a")
    await service.bind_verified_runtime(1, PI, "workspace-a")
    binding, events = await read_binding(sessions)
    assert binding["checkpoint_session_id"] == 1
    assert binding["execution_round"] == 2
    assert binding["backend"] == "pi" and binding["version"] == "1.5.2"
    assert [event["kind"] for event in events] == [
        "legacy_capability_audit",
        "native_runtime_binding",
    ]
    assert events[-1]["checkpoint_session_id"] == 1
    assert "ownership_token" not in events[-1]
    assert "native_session_id" not in binding


@pytest.mark.asyncio
async def test_native_turn_pins_the_artifact_and_blocks_unverified_recovery(binding_db):
    sessions, workspace = binding_db
    service = checkpoint(workspace)
    pin = RuntimePin(
        artifact_id=5,
        identity=ArtifactIdentity(
            backend="codex_app_server",
            version="0.170.0",
            protocol="jsonl",
            digest="sha256:" + "b" * 64,
        ),
        admitted_revision=4,
    )
    ids = {"native_session_id": "thread_workspace", "native_turn_id": "turn_workspace"}
    await service.bind_native_turn(1, pin, "workspace-a", **ids)
    await service.bind_native_turn(1, pin, "workspace-a", **ids)
    binding, events = await read_binding(sessions)
    assert binding["runtime_pin"] == pin.model_dump(mode="json")
    assert {key: binding[key] for key in ids} == ids
    assert len(events) == 1 and events[0]["backend"] == "codex_app_server"
    assert not ids.keys() & events[0].keys()
    async with sessions() as db:
        task = await db.get(AgentTeamTask, 1)
        visible = await service.public_runtime_binding(db, task)
        assert visible == {
            "backend": "codex_app_server",
            "version": "0.170.0",
            "protocol": "jsonl",
            "execution_round": 2,
            "state": "current",
        }
    with pytest.raises(RuntimeBindingConflict, match="incompatible"):
        await service.bind_native_turn(
            1, pin, "workspace-a", **{**ids, "native_turn_id": "replacement"}
        )
    with pytest.raises(RuntimeBindingConflict, match="incompatible"):
        await service.bind_verified_runtime(1, PI, "workspace-a")
    with pytest.raises(RuntimeBindingConflict, match="verification of its saved turn"):
        await service.get_resume_cursor()


@pytest.mark.asyncio
async def test_parallel_workers_cannot_overwrite_one_binding(binding_db):
    sessions, workspace = binding_db
    outcomes = await asyncio.gather(
        checkpoint(workspace).bind_verified_runtime(1, PI, "workspace-a"),
        checkpoint(workspace, "second").bind_verified_runtime(1, PI, "workspace-a"),
        return_exceptions=True,
    )
    assert sum(outcome is None for outcome in outcomes) == 1
    assert sum(isinstance(outcome, RuntimeBindingConflict) for outcome in outcomes) == 1
    original, events = await read_binding(sessions)
    assert len(events) == 1
    assert original["workspace_identity"] == "workspace-a"


@pytest.mark.asyncio
async def test_restart_requires_same_runtime_workspace_and_authoritative_checkpoint(
    binding_db,
):
    sessions, workspace = binding_db
    await checkpoint(workspace).bind_verified_runtime(1, PI, "workspace-a")
    async with sessions() as db:
        (await db.get(ServiceExecutionOwnership, "first")).state = "stopped"
        task = await db.get(AgentTeamTask, 1)
        task.execution_round = 3
        task.resume_count = 1
        db.add(
            AgentTeamSession(
                task_id=1, iteration_number=1, role_name="agent", status="blocked"
            )
        )
        await db.commit()
    assert (await ConversationCheckpointService(1).get_resume_cursor()).session_id == 1
    resumed = checkpoint(workspace, "second", execution_round=3, resume_count=1)
    with pytest.raises(RuntimeBindingConflict, match="incompatible"):
        await resumed.bind_verified_runtime(
            1, {**PI, "version": "2.0.0"}, "workspace-a"
        )
    with pytest.raises(RuntimeBindingConflict, match="incompatible"):
        await resumed.bind_verified_runtime(1, PI, "workspace-b")
    with pytest.raises(RuntimeBindingConflict, match="admission changed"):
        await checkpoint(workspace).bind_verified_runtime(1, PI, "workspace-a")
    await resumed.bind_verified_runtime(1, PI, "workspace-a")
    binding, events = await read_binding(sessions)
    assert (
        binding["execution_round"],
        binding["resume_count"],
        binding["ownership_token"],
    ) == (3, 1, "second")
    assert [event["execution_round"] for event in events] == [2, 3]


@pytest.mark.asyncio
async def test_only_fresh_later_round_can_bind_a_rebuilt_workspace(binding_db):
    sessions, workspace = binding_db
    await checkpoint(workspace).bind_verified_runtime(1, PI, "workspace-a")
    async with sessions() as db:
        (await db.get(ServiceExecutionOwnership, "first")).state = "stopped"
        new_session = AgentTeamSession(task_id=1, iteration_number=1, role_name="agent")
        db.add(new_session)
        await db.commit()
    with pytest.raises(RuntimeBindingConflict, match="incompatible"):
        await checkpoint(workspace, "second", fresh=True).bind_verified_runtime(
            new_session.id, PI, "workspace-b"
        )
    async with sessions() as db:
        (await db.get(AgentTeamTask, 1)).execution_round = 3
        await db.commit()
    await checkpoint(
        workspace, "second", execution_round=3, fresh=True
    ).bind_verified_runtime(new_session.id, PI, "workspace-b")
    binding, events = await read_binding(sessions)
    assert binding["checkpoint_session_id"] == new_session.id
    assert [event["workspace_identity"] for event in events] == [
        "workspace-a",
        "workspace-b",
    ]


@pytest.mark.asyncio
async def test_binding_and_audit_rollback_together(binding_db, monkeypatch):
    sessions, workspace = binding_db
    service = checkpoint(workspace)
    await service.record_control_event({"kind": "legacy_capability_audit"})
    append = service._append_control_event

    async def interrupted(*args):
        await append(*args)
        raise RuntimeError("fixture abort")

    with monkeypatch.context() as patch:
        patch.setattr(service, "_append_control_event", interrupted)
        with pytest.raises(RuntimeError, match="fixture abort"):
            await service.bind_verified_runtime(1, PI, "workspace-a")
    binding, events = await read_binding(sessions)
    assert binding is None and len(events) == 1
    await service.bind_verified_runtime(1, PI, "workspace-a")
    assert (await read_binding(sessions))[0]["workspace_identity"] == "workspace-a"


@pytest.mark.asyncio
@pytest.mark.parametrize("replaced_workspace", [False, True])
async def test_verified_binding_gates_lifecycle_and_model(
    binding_db, monkeypatch, platform_runtime_transport, replaced_workspace
):
    from backend.services.agent_team import fullstack_expert as runtime

    sessions, workspace = binding_db
    service = checkpoint(workspace)
    agent = FullStackExpertAgent(
        workspace,
        AgentTeamWorkspaceService(workspace.parent),
        checkpoint=service,
        session_id=1,
    )
    original_identity = agent._runtime_workspace_identity()
    if replaced_workspace:
        await service.bind_verified_runtime(1, PI, original_identity)
        workspace.rename(workspace.with_name("previous-worktree"))
        workspace.mkdir()
        assert agent._runtime_workspace_identity() != original_identity

    async def model_reply(**_kwargs):
        current, _events = await read_binding(sessions)
        assert current["backend"] == "pi" and current["version"] == PI["version"]
        assert current["workspace_identity"] == original_identity
        finish = SimpleNamespace(
            id="finish",
            function=SimpleNamespace(
                name="finish_task", arguments='{"summary":"fixture"}'
            ),
        )
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content="", tool_calls=[finish])
                )
            ],
            usage=None,
        )

    model = AsyncMock(side_effect=model_reply)
    monkeypatch.setattr(
        runtime,
        "create_agent_team_client",
        AsyncMock(
            return_value=(
                SimpleNamespace(
                    resolve_role_primary_candidate=AsyncMock(return_value=None),
                    call_with_retry=model,
                ),
                SimpleNamespace(agent_role="agent_team"),
            )
        ),
    )
    hooks = AsyncMock()
    harness = runtime.create_harness_runtime

    def observed(**kwargs):
        result = harness(**kwargs)
        monkeypatch.setattr(result.hooks, "emit", hooks)
        return result

    monkeypatch.setattr(runtime, "create_harness_runtime", observed)
    monkeypatch.setattr("backend.webui.sse.publish_event", AsyncMock())
    result = await agent.execute("task", "fixture", source_type="cloud")
    started = any(call.args[0] == "session_start" for call in hooks.await_args_list)
    if replaced_workspace:
        assert result.error == "runtime_binding_conflict"
        model.assert_not_awaited()
        assert not started
    else:
        assert result.success and started
        model.assert_awaited_once()
