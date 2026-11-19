import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI, Request
from sqlalchemy import select

from backend.api.v1 import chat
from backend.api.v1.deps import require_api_auth
from backend.core.ai_protocol.models import ProtocolFamily
from backend.models.agent_team_models import (
    AgentCloudPublication,
    AgentCloudSubmission,
    AgentTeamTask,
)
from backend.models.chat_models import ChatAction, ChatConversation, ChatTurn
from backend.services import (
    chat_codex_read_only,
    chat_followups,
    chat_service,
    chat_tools,
)
from backend.services.billing_context import get_billing_context
from backend.services.chat_execution_scope import active_chat_turn
from backend.services.codex_app_server import CodexReadOnlyCall, CodexTurnResult
from backend.services.service_execution_capacity import (
    current_service_execution_ownership,
)
from backend.webui.deps import generate_csrf_token, get_db
from tests.test_chat_service import OTHER, USER, create
from tests.test_chat_service import chat_db as chat_db_fixture
from tests.test_codex_chat_execution_scope import IMAGE
from tests.test_codex_responses_meter import _upstream_candidate

chat_db = chat_db_fixture

_REPOSITORY = SimpleNamespace(id=23, full_name="owner/project")
_SHA = "b" * 40


@pytest.fixture
def native_api(chat_db, monkeypatch, tmp_path):
    app = FastAPI()
    app.include_router(chat.router, prefix="/api/v1")
    candidate = _upstream_candidate()
    authorize = AsyncMock(return_value=_REPOSITORY)
    monkeypatch.setattr(chat_tools, "open_repository", authorize)
    monkeypatch.setattr(
        chat_codex_read_only,
        "resolve_role_from_config",
        AsyncMock(return_value=SimpleNamespace(candidates=[candidate])),
    )
    policy = SimpleNamespace(
        model_id=candidate.model.model_id,
        image_digest=IMAGE,
        admits=lambda **kwargs: (
            kwargs["chat_requested"] and kwargs["read_tool_requested"]
        ),
    )
    control = SimpleNamespace(run_read_tool_turn=AsyncMock())
    opens = []

    def create_control(runner, **values):
        opens.append((runner, values))
        return control

    app.state.codex_enrollment = SimpleNamespace(
        socket_path=str(tmp_path / "sandboxd.sock"),
        policy=policy,
        create_control=create_control,
    )
    app.state.runtime_host_registry = SimpleNamespace(
        diagnostics=AsyncMock(
            return_value=[
                SimpleNamespace(
                    backend="codex_app_server",
                    manifest_digest=None,
                    local_config_digest=IMAGE,
                )
            ]
        )
    )

    class Runner:
        def __init__(self, workspace, workspaces, **kwargs):
            self.workspace = Path(workspace)
            self.workspace_key = self.workspace.name
            assert workspaces.base_dir == tmp_path
            assert kwargs["expected_runtime"] == "docker"
            assert "expected_runner_image_digest" not in kwargs
            assert list(self.workspace.iterdir()) == []

    monkeypatch.setattr(
        chat_codex_read_only,
        "AgentTeamWorkspaceService",
        lambda: SimpleNamespace(base_dir=tmp_path),
    )
    monkeypatch.setattr(chat_codex_read_only, "SandboxExecutionRunner", Runner)
    monkeypatch.setattr(chat_service, "finish_billing_operation", AsyncMock())

    async def db_dependency():
        async with chat_db() as db:
            yield db

    async def test_identity(request: Request):
        return OTHER if request.headers.get("authorization") == "Bearer other" else USER

    app.dependency_overrides[get_db] = db_dependency
    app.dependency_overrides[require_api_auth] = test_identity
    transport = httpx.ASGITransport(app=app)
    return app, transport, control, opens, authorize, candidate


async def _publication(factory, *, identifier, actor):
    operation = f"operation-{identifier}"
    async with factory() as db:
        db.add_all(
            [
                AgentTeamTask(
                    id=identifier,
                    source_type="cloud",
                    repo_full_name="owner/project",
                    repo_owner="owner",
                    repo_name="project",
                    title="Private task title",
                    started_by="owner" if actor == 1 else "other",
                    status="completed",
                    current_phase="completed",
                    pr_number=12,
                    pr_url="https://github.com/owner/project/pull/12",
                    base_commit_sha="a" * 40,
                    pr_head_sha=_SHA,
                    resume_count=1,
                    billing_operation_id=operation,
                ),
                AgentCloudSubmission(
                    request_key=f"{identifier:064d}",
                    intent_digest="c" * 64,
                    task_id=identifier,
                    actor_user_id=actor,
                    reference_context="Private task context",
                ),
                AgentCloudPublication(
                    task_id=identifier,
                    generation=1,
                    operation_id=operation,
                    commit_sha=_SHA,
                    pr_body="Private pull request body",
                ),
            ]
        )
        await db.commit()


def _events(response):
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/event-stream")
    return [
        json.loads(line[6:])
        for line in response.text.splitlines()
        if line.startswith("data: ")
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario", ["owned", "other_task", "repository_revoked", "invalid_number"]
)
async def test_owned_codex_chat_turn_pins_identity_and_never_replays(
    chat_db, native_api, monkeypatch, scenario
):
    app, transport, control, opens, authorize, candidate = native_api
    conversation = await create(chat_db, repo=True)
    await _publication(chat_db, identifier=41, actor=1)
    await _publication(chat_db, identifier=42, actor=2)
    async with chat_db() as db:
        db.add(
            ChatTurn(
                id=str(uuid4()),
                conversation_id=conversation,
                request_id=str(uuid4()),
                request_digest="d" * 64,
                message="Earlier private conversation",
                answer="Earlier private answer",
                status="completed",
            )
        )
        await db.commit()
    monkeypatch.setattr(
        chat_service,
        "get_platform_runtime",
        lambda: pytest.fail("The native lane may not start or require Pi"),
    )
    prompt = "Read the published evidence for this Cloud task."

    async def turn(message, *, provider_client, execute, on_delta):
        assert message == prompt
        assert len(opens) == 1
        runner, values = opens[0]
        scope, owner, tool = values["chat"], values["owner"], values["read_tool"]
        assert scope.conversation_id == conversation and scope.user_id == 1
        assert scope.repository_id == "23" and scope.approval_mode == "ask"
        assert current_service_execution_ownership("chat") == owner
        assert get_billing_context().operation_id == scope.turn_id
        assert get_billing_context().feature == "chat"
        assert values["candidate"] is candidate
        assert tool.name == "sakura_cloud_task_evidence"
        assert tool.input_schema == {
            "type": "object",
            "properties": {"number": {"type": "integer"}},
            "required": ["number"],
            "additionalProperties": False,
        }
        async with chat_db() as db:
            assert await db.scalar(active_chat_turn(scope, owner)) == scope.turn_id
            row = await db.get(ChatTurn, scope.turn_id)
            assert row.codex_image_digest == IMAGE
            assert row.codex_workspace_key == runner.workspace_key
            with pytest.raises(
                chat_service.ChatError, match="chat_native_steering_unavailable"
            ):
                await chat_followups.enqueue(
                    db,
                    conversation_id=conversation,
                    owner_id=1,
                    request_id=str(uuid4()),
                    message="Steer the turn",
                    delivery="steer",
                )
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test"
        ) as observer:
            detail = await observer.get(base, params={"q": "absent from every message"})
            assert detail.status_code == 200
            assert detail.json()["turns"] == []
            assert detail.json()["running_runtime"] == "codex_read_only"
            assert detail.json()["active_pi_approval"] is None
            switch = await observer.patch(
                f"{base}/turns/{scope.turn_id}/approval",
                json={"approval_mode": "bypass"},
                headers={"X-CSRF-Token": generate_csrf_token()},
            )
            assert switch.status_code == 409
        if scenario == "repository_revoked":
            authorize.return_value = SimpleNamespace(
                id=55, full_name=_REPOSITORY.full_name
            )
        task = (
            0
            if scenario == "invalid_number"
            else 42
            if scenario == "other_task"
            else 41
        )
        evidence = json.loads(
            await execute(
                CodexReadOnlyCall(
                    "thread", "turn", "tool-call", tool.name, {"number": task}
                )
            )
        )
        if scenario == "owned":
            assert evidence["id"] == 41
            assert evidence["artifacts"][0]["published_commit_sha"] == _SHA
            assert set(evidence) == {"id", "artifacts"}
            assert "Private" not in json.dumps(evidence)
        else:
            assert evidence == {"error": "tool_unavailable_or_denied"}
        await on_delta("Fixture ")
        await on_delta("result")
        return CodexTurnResult("thread", "turn", "completed", False)

    control.run_read_tool_turn.side_effect = turn
    base = f"/api/v1/chat/conversations/{conversation}"
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://test",
        headers={
            "Authorization": "Bearer owner",
            "X-CSRF-Token": generate_csrf_token(),
        },
    ) as client:
        discovery = await client.get(f"{base}/codex-read-only")
        assert discovery.status_code == 200
        assert discovery.json() == {
            "backend": "codex_app_server",
            "scope": "cloud_task_evidence",
            "available": True,
            "models": [
                {
                    "id": chat_service.chat_model_option_id(candidate),
                    "label": candidate.model.display_name,
                    "provider": candidate.provider.label,
                }
            ],
        }
        body = {
            "request_id": str(uuid4()),
            "message": prompt,
            "model_option_id": discovery.json()["models"][0]["id"],
        }
        path = f"{base}/codex-read-only/turns"
        events = _events(await client.post(path, json=body))
        assert [item["type"] for item in events] == [
            "admitted",
            "tool",
            "text",
            "text",
            "done",
        ]
        assert events[0]["runtime"] == "codex_read_only"
        assert events[1]["status"] == ("completed" if scenario == "owned" else "failed")
        assert events[-1]["status"] == "completed"
        turn_id = events[0]["turn_id"]
        app.state.codex_enrollment = None
        assert _events(await client.post(path, json=body)) == [
            {"type": "admitted", "turn_id": turn_id, "replayed": True}
        ]
        assert (await client.post(f"{base}/turns", json=body)).status_code == 409
        assert (
            await client.post(path, json={**body, "message": "Changed request"})
        ).status_code == 409
        saved = (await client.get(base)).json()["turns"][-1]
        assert (
            saved["runtime"] == "codex_read_only"
            and saved["answer"] == "Fixture result"
        )
    assert control.run_read_tool_turn.await_count == 1
    assert not opens[0][0].workspace.exists()
    async with chat_db() as db:
        row = await db.get(ChatTurn, turn_id)
        assert row.codex_workspace_key == opens[0][0].workspace_key
        assert (await db.get(ChatConversation, conversation)).active_turn_id is None
        assert await db.scalar(select(ChatAction.id)) is None


@pytest.mark.asyncio
async def test_codex_capability_refuses_ownership_protocol_artifact_and_scope_mismatches(
    chat_db, native_api, monkeypatch
):
    app, transport, _, opens, authorize, candidate = native_api
    conversation = await create(chat_db, repo=True)
    base = f"/api/v1/chat/conversations/{conversation}/codex-read-only"
    body = {"request_id": str(uuid4()), "message": "A scoped read"}
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://test",
        headers={
            "Authorization": "Bearer owner",
            "X-CSRF-Token": generate_csrf_token(),
        },
    ) as client:
        assert (
            await client.get(base, headers={"Authorization": "Bearer other"})
        ).status_code == 404
        assert (
            await client.post(
                f"{base}/turns", json=body, headers={"Authorization": "Bearer other"}
            )
        ).status_code == 404
        authorize.assert_not_awaited()
        for extra in (
            {"image": "data"},
            {"approval_mode": "bypass"},
            {"mcp_reads_enabled": True},
        ):
            assert (
                await client.post(f"{base}/turns", json={**body, **extra})
            ).status_code == 422
        assert (
            await client.post(
                f"{base}/turns", json={**body, "model_option_id": "0" * 64}
            )
        ).status_code == 422

        authorize.return_value = SimpleNamespace(id=24, full_name=_REPOSITORY.full_name)
        assert (await client.get(base)).json()["available"] is False
        assert (await client.post(f"{base}/turns", json=body)).status_code == 503
        authorize.return_value = _REPOSITORY

        diagnostics = app.state.runtime_host_registry.diagnostics
        artifact = diagnostics.return_value[0]
        diagnostics.return_value = [
            SimpleNamespace(
                backend="codex_app_server",
                manifest_digest=None,
                local_config_digest="sha256:" + "c" * 64,
            )
        ]
        assert (await client.get(base)).json()["available"] is False
        diagnostics.return_value = [artifact]

        role = AsyncMock(
            return_value=SimpleNamespace(
                candidates=[
                    replace(candidate, protocol=ProtocolFamily.OPENAI_COMPATIBLE)
                ]
            )
        )
        monkeypatch.setattr(chat_codex_read_only, "resolve_role_from_config", role)
        diagnostics.reset_mock()
        assert (await client.get(base)).json() == {
            "available": False,
            "backend": "codex_app_server",
            "scope": "cloud_task_evidence",
            "models": [],
        }
        diagnostics.assert_not_awaited()
    assert not opens
    async with chat_db() as db:
        assert await db.scalar(select(ChatTurn.id)) is None
