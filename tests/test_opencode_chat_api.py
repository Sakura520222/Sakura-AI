"""Native Chat uses the selected artifact, shared history, and the real turn fence."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI, Request
from sqlalchemy import select

from backend.api.v1 import chat, deps
from backend.models.chat_models import ChatTurn
from backend.models.database import ConfigRevision
from backend.models.runtime_catalog_models import RuntimeArtifact, RuntimeSelection
from backend.services import chat_opencode, chat_service
from backend.services.billing_context import get_billing_context
from backend.services.chat_execution_scope import active_chat_turn
from backend.webui.deps import generate_csrf_token, get_db
from tests.test_chat_service import OTHER, USER, create
from tests.test_chat_service import chat_db as chat_db_fixture
from tests.test_opencode_provider_relay import _route
from tests.test_runtime_catalog import FakeHostRegistry, identity

chat_db = chat_db_fixture
_BASE = "/api/v1/chat"
_ARTIFACT = identity("1.19.6", "e", backend="opencode")


def events(response):
    assert response.status_code == 200
    return [
        json.loads(line[6:])
        for line in response.text.splitlines()
        if line.startswith("data: ")
    ]


@pytest.mark.asyncio
async def test_opencode_turn_and_queued_followup_keep_the_owned_model_and_history(
    chat_db, tmp_path, monkeypatch
):
    candidate = _route()
    selected_model = chat_service.chat_model_option_id(candidate)
    registry = FakeHostRegistry()
    registry.allow(_ARTIFACT)
    policy = SimpleNamespace(
        model_id=candidate.model.model_id,
        image_digest=f"registry.example/opencode@{_ARTIFACT.digest}",
        admits=lambda **_: True,
    )
    app = FastAPI()
    app.include_router(chat.router, prefix="/api/v1")
    app.state.runtime_host_registry = registry
    conversation = await create(chat_db)
    admitted = asyncio.Event()
    allow_reply = asyncio.Event()
    prompts = []
    invocations = []

    class Runner:
        def __init__(self, workspace, _service, **_options):
            self.workspace = Path(workspace)
            self.workspace_key = self.workspace.name

    def create_control(runner, *, owner, candidate, chat, runtime_pin):
        async def run(prompt, *, on_session, on_text, **_options):
            assert runtime_pin.identity == _ARTIFACT
            assert get_billing_context().operation_id == chat.turn_id
            assert get_billing_context().feature == "chat"
            assert chat.user_id == USER["user_id"]
            assert get_billing_context().user_id == USER["user_id"]
            assert chat.conversation_id == conversation
            assert chat.repository_id is None
            assert candidate.account_id
            assert runner.workspace.is_dir()
            await on_session("ses_fixture_chat")
            async with chat_db() as db:
                row = await db.get(ChatTurn, chat.turn_id)
                assert row.runtime_session_id == "ses_fixture_chat"
                assert row.runtime_workspace_key == runner.workspace_key
                assert row.runtime_model_option_id == selected_model
                assert await db.scalar(active_chat_turn(chat, owner)) == chat.turn_id
            invocations.append(runner.workspace)
            prompts.append(json.loads(prompt.split("\n", 1)[1]))
            admitted.set()
            await allow_reply.wait()
            await on_text("Native ")
            await on_text("answer")
            return SimpleNamespace(stop_reason="end_turn")

        return SimpleNamespace(run=run)

    app.state.opencode_enrollment = SimpleNamespace(
        policy=policy,
        socket_path=str(tmp_path / "sandboxd.sock"),
        create_control=create_control,
    )

    async def session():
        async with chat_db() as db:
            yield db

    async def user(request: Request):
        return OTHER if request.headers.get("Authorization") == "Bearer other" else USER

    app.dependency_overrides[get_db] = session
    app.dependency_overrides[deps.require_api_auth] = user
    monkeypatch.setattr(
        chat_opencode,
        "resolve_role_from_config",
        AsyncMock(return_value=SimpleNamespace(candidates=[candidate])),
    )
    monkeypatch.setattr(chat_opencode, "SandboxExecutionRunner", Runner)
    monkeypatch.setattr(
        chat_opencode,
        "AgentTeamWorkspaceService",
        lambda: SimpleNamespace(base_dir=tmp_path),
    )
    monkeypatch.setattr(chat_service, "finish_billing_operation", AsyncMock())
    pi = AsyncMock(side_effect=AssertionError("OpenCode may not fall back to Pi"))
    monkeypatch.setattr(chat_service, "_run_chat", pi)

    async with chat_db.kw["bind"].begin() as connection:
        for model in (ConfigRevision, RuntimeArtifact, RuntimeSelection):
            await connection.run_sync(model.__table__.create)

    path = f"{_BASE}/conversations/{conversation}"
    req = {
        "request_id": str(uuid4()),
        "message": "Remember the words cedar lake",
        "runtime_backend": "opencode",
        "model_option_id": selected_model,
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"X-CSRF-Token": generate_csrf_token()},
    ) as browser:
        assert not (await browser.get(f"{_BASE}/opencode")).json()["available"]
        assert (await browser.post(f"{path}/turns", json=req)).status_code == 503
        async with chat_db() as db:
            db.add(ConfigRevision(scope_key="runtime-catalog/opencode", revision=2))
            db.add(RuntimeArtifact(id=50, source="sandboxd", **_ARTIFACT.model_dump()))
            await db.flush()
            db.add(RuntimeSelection(backend="opencode", active_id=50))
            await db.commit()
        options = (await browser.get(f"{_BASE}/opencode")).json()
        assert options["available"] and options["version"] == "1.19.6"
        assert [item["id"] for item in options["models"]] == [selected_model]
        assert (
            await browser.post(f"{path}/turns", json={**req, "approval_mode": "bypass"})
        ).status_code == 422
        first = asyncio.create_task(browser.post(f"{path}/turns", json=req))
        ready = asyncio.create_task(admitted.wait())
        try:
            async with asyncio.timeout(10):
                done, _ = await asyncio.wait(
                    (first, ready), return_when=asyncio.FIRST_COMPLETED
                )
                if first in done:
                    pytest.fail(
                        f"Native turn ended before its session was bound: {events(await first)}"
                    )
            detail = (await browser.get(path)).json()
            assert detail["running_runtime"] == "opencode"
            assert detail["active_pi_approval"] is None
            assert detail["running_model_option_id"] == selected_model
            turn_id = detail["turns"][0]["id"]
            assert (
                await browser.patch(
                    f"{path}/turns/{turn_id}/approval", json={"approval_mode": "bypass"}
                )
            ).status_code == 409
            assert (
                await browser.get(path, headers={"Authorization": "Bearer other"})
            ).status_code == 404
            followup = {
                **req,
                "request_id": str(uuid4()),
                "message": "What were the words?",
            }
            queued = await browser.post(
                f"{path}/followups", json={**followup, "delivery": "queue"}
            )
            assert queued.status_code == 202
            assert queued.json()["runtime_backend"] == "opencode"
            next_path = f"{path}/followups/{queued.json()['id']}/start"
        finally:
            allow_reply.set()
            if not ready.done():
                ready.cancel()
        first_events = events(await first)
        assert first_events[0]["runtime"] == "opencode"
        assert [frame["text"] for frame in first_events if frame["type"] == "text"] == [
            "Native ",
            "answer",
        ]
        assert first_events[-1]["status"] == "completed"

        async with chat_db() as db:
            selection = await db.get(RuntimeSelection, "opencode")
            selection.active_id = None
            await db.commit()
        assert (await browser.post(next_path)).status_code == 503
        assert events(await browser.post(f"{path}/turns", json=req))[0]["replayed"]
        wrong_runtime = await browser.post(
            f"{path}/turns", json={**req, "runtime_backend": "pi"}
        )
        assert wrong_runtime.status_code == 409
        assert len(prompts) == 1
        async with chat_db() as db:
            (await db.get(RuntimeSelection, "opencode")).active_id = 50
            await db.commit()
        assert events(await browser.post(next_path))[-1]["status"] == "completed"
        saved = (await browser.get(path)).json()["turns"]
        assert [item["runtime"] for item in saved] == ["opencode", "opencode"]
        assert [item["runtime_version"] for item in saved] == ["1.19.6", "1.19.6"]
        assert all("runtime_session_id" not in item for item in saved)

    assert prompts[0]["request"] == req["message"]
    assert prompts[1]["request"] == "What were the words?"
    assert {"role": "user", "content": req["message"]} in prompts[1]["context"]
    assert {"role": "assistant", "content": "Native answer"} in prompts[1]["context"]
    assert all(not path.exists() for path in invocations)
    async with chat_db() as db:
        assert len((await db.scalars(select(ChatTurn))).all()) == 2
    pi.assert_not_awaited()
