"""Chat memory lifecycle, ownership and source fences on a real database."""

import hashlib
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI, Header
from sqlalchemy import select, update

from backend.api.v1.chat import router
from backend.api.v1.deps import require_api_auth
from backend.core.time_service import now_utc
from backend.models.chat_models import (
    ChatConversation,
    ChatTurn,
    UserMemory,
    UserMemoryRevision,
)
from backend.services import chat_service, chat_tools
from backend.services import user_memory_service as memory
from backend.webui.deps import generate_csrf_token, get_db
from tests.test_chat_service import chat_db as chat_db_fixture

chat_db = chat_db_fixture


async def source(
    db_factory,
    owner,
    message,
    *,
    repository=None,
    repository_id=None,
    status="completed",
):
    conversation_id, turn_id = str(uuid4()), str(uuid4())
    async with db_factory() as db:
        db.add(
            ChatConversation(
                id=conversation_id,
                owner_id=owner,
                title="A recorded chat",
                repository=repository,
                repository_id=repository_id,
            )
        )
        await db.flush()
        db.add(
            ChatTurn(
                id=turn_id,
                conversation_id=conversation_id,
                request_id=str(uuid4()),
                request_digest=hashlib.sha256(message.encode()).hexdigest(),
                message=message,
                answer="An assistant response that was never approved as memory.",
                status=status,
                finished_at=now_utc(),
            )
        )
        await db.commit()
    return f"/chat/conversations/{conversation_id}", turn_id


@pytest_asyncio.fixture
async def memory_http(chat_db):
    app = FastAPI()
    app.include_router(router)

    async def db_dependency():
        async with chat_db() as db:
            yield db

    def identity(x_fixture_owner: int = Header(default=1)):
        return {
            "user_id": x_fixture_owner,
            "sub": "owner" if x_fixture_owner == 1 else "other",
            "role": "super_admin",
        }

    app.dependency_overrides[get_db] = db_dependency
    app.dependency_overrides[require_api_auth] = identity
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://fixture"
    ) as client:
        yield client, {"X-CSRF-Token": generate_csrf_token()}


@pytest.mark.asyncio
async def test_only_owned_completed_user_quotes_can_be_captured(memory_http, chat_db):
    http, csrf = memory_http
    path, turn = await source(chat_db, 1, "Please use two spaces in TypeScript.")
    other_path, other_turn = await source(chat_db, 2, "Other user private details.")
    _, stale = await source(chat_db, 1, "Unfinished.", status="failed")
    payload = {"turn_id": turn, "quote": "two spaces in TypeScript"}
    assert (await http.post(path + "/memories", json=payload)).status_code == 422
    assert (
        await http.post(
            path + "/memories", json=payload, headers={"X-CSRF-Token": "bad"}
        )
    ).status_code == 403
    assert (
        await http.post(
            path + "/memories", json=payload, headers={**csrf, "X-Fixture-Owner": "2"}
        )
    ).status_code == 404
    assert (
        await http.post(other_path + "/memories", json=payload, headers=csrf)
    ).status_code == 404
    for not_owned in (other_turn, stale):
        submitted = {**payload, "turn_id": not_owned}
        assert (
            await http.post(path + "/memories", json=submitted, headers=csrf)
        ).status_code == 404
    response = await http.post(
        path + "/memories",
        json={**payload, "quote": "assistant response"},
        headers=csrf,
    )
    assert (
        response.status_code == 422
        and response.json()["detail"] == "chat_memory_quote_mismatch"
    )
    oversized = "private fixture value" * 90
    response = await http.post(
        path + "/memories", json={**payload, "quote": oversized}, headers=csrf
    )
    assert response.status_code == 422 and oversized not in response.text
    assert response.headers["Cache-Control"] == "no-store"
    valid = await http.post(path + "/memories", json=payload, headers=csrf)
    assert valid.status_code == 200 and valid.json()["created"] is True
    repeat = await http.post(path + "/memories", json=payload, headers=csrf)
    assert repeat.json() == {"id": valid.json()["id"], "created": False}
    detail = await http.get(path + "/memories/" + str(valid.json()["id"]))
    assert detail.json()["source_turn_id"] == turn
    assert detail.json()["source_conversation_id"] == path.rsplit("/", 1)[-1]
    assert detail.json()["evidence"] == payload["quote"]
    assert detail.headers["Cache-Control"] == "no-store"


@pytest.mark.asyncio
async def test_verification_correction_conflict_expiry_and_erasure(
    memory_http, chat_db
):
    http, csrf = memory_http
    path, turn = await source(chat_db, 1, "Use two spaces in TypeScript.")
    body = {"turn_id": turn, "quote": "two spaces in TypeScript"}
    record_id = (await http.post(path + "/memories", json=body, headers=csrf)).json()[
        "id"
    ]
    record_path = f"{path}/memories/{record_id}"
    scope = memory.UserMemoryScope(1, None)
    async with chat_db() as db:
        assert (
            await memory.personal_memory_context(db, scope, "TypeScript indentation")
            == []
        )
    decision = {
        "version": 1,
        "status": "verified",
        "content": "Use two spaces for TypeScript indentation.",
    }
    response = await http.patch(record_path, json=decision, headers=csrf)
    assert response.json()["version"] == 2
    assert (
        await http.patch(record_path, json=decision, headers=csrf)
    ).status_code == 409
    async with chat_db() as db:
        assert await memory.personal_memory_context(
            db, scope, "Can you help with TypeScript?"
        ) == [decision["content"]]
        assert await memory.personal_memory_context(db, scope, "Python") == []
        assert (
            await memory.personal_memory_context(
                db, memory.UserMemoryScope(2, None), "TypeScript"
            )
            == []
        )
    correction = decision | {
        "version": 2,
        "content": "Use four spaces for TypeScript indentation.",
    }
    assert (await http.patch(record_path, json=correction, headers=csrf)).json()[
        "version"
    ] == 3
    record = (await http.get(record_path)).json()
    assert [row["version"] for row in record["history"]] == [3, 2, 1]
    assert record["content"] == correction["content"]
    assert record["evidence"] == body["quote"]
    async with chat_db() as db:
        await db.execute(
            update(UserMemory).values(expires_at=now_utc() - timedelta(seconds=1))
        )
        await db.commit()
        assert await memory.personal_memory_context(db, scope, "TypeScript") == []
    assert (await http.get(record_path)).json()["status"] == "expired"
    assert (
        await http.patch(
            record_path, json={"version": 3, "status": "deleted"}, headers=csrf
        )
    ).status_code == 200
    assert (await http.get(record_path)).status_code == 404
    assert (
        await http.post(path + "/memories", json=body, headers=csrf)
    ).status_code == 409
    async with chat_db() as db:
        removed = await db.get(UserMemory, record_id)
        assert removed.content == removed.evidence == ""
        assert removed.status == "deleted"
        assert (await db.get(UserMemoryRevision, (record_id, 4))).status == "deleted"
        assert (await db.get(ChatTurn, turn)).message.startswith("Use two spaces")


@pytest.mark.asyncio
async def test_repository_scope_rechecks_current_identity_and_source_deletion(
    memory_http, chat_db, monkeypatch
):
    http, csrf = memory_http
    repo, turn = await source(
        chat_db,
        1,
        "Read YAML files carefully.",
        repository="owner/one",
        repository_id="13",
    )
    other_repo, _ = await source(
        chat_db, 1, "YAML", repository="owner/two", repository_id="27"
    )
    same_repo, _ = await source(
        chat_db, 1, "YAML", repository="owner/renamed", repository_id="13"
    )
    home, _ = await source(chat_db, 1, "YAML")
    other_owner, _ = await source(
        chat_db, 2, "YAML", repository="owner/one", repository_id="13"
    )
    repo_ids = {"owner/one": 13, "owner/renamed": 13, "owner/two": 27}

    async def open_repo(name, username):
        if name not in repo_ids:
            raise chat_tools.RepositoryAccessError("chat_repository_denied")
        return SimpleNamespace(id=repo_ids[name], full_name=name)

    monkeypatch.setattr(chat_tools, "open_repository", open_repo)
    captured = await http.post(
        repo + "/memories",
        json={"turn_id": turn, "quote": "YAML files carefully"},
        headers=csrf,
    )
    record_id = captured.json()["id"]
    verify = await http.patch(
        f"{repo}/memories/{record_id}",
        json={
            "version": 1,
            "status": "verified",
            "content": "Read YAML carefully.",
        },
        headers=csrf,
    )
    assert verify.status_code == 200
    search_payload = {"q": "YAML"}
    search = await http.post(same_repo + "/memories/search", json=search_payload, headers=csrf)
    assert search.json()["items"][0]["id"] == record_id
    for outside in (home, other_repo):
        search = await http.post(outside + "/memories/search", json=search_payload, headers=csrf)
        assert search.json()["items"] == []
        assert (await http.get(f"{outside}/memories/{record_id}")).status_code == 404
    assert (
        await http.get(other_owner + "/memories", headers={"X-Fixture-Owner": "2"})
    ).json()["items"] == []
    repo_ids["owner/one"] = 99
    assert (await http.get(repo + "/memories")).json()[
        "detail"
    ] == "chat_repository_changed"
    del repo_ids["owner/one"]
    assert (await http.get(repo + "/memories")).status_code == 403
    # The owner can still erase data from the original conversation.
    assert (await http.delete(repo, headers=csrf)).status_code == 200
    assert (await http.get(same_repo + "/memories")).json()["items"] == []
    async with chat_db() as db:
        erased = await db.get(UserMemory, record_id)
        assert erased.content == erased.evidence == "" and erased.version == 3
        owned_scope = memory.UserMemoryScope(1, "13")
        assert await memory.personal_memory_context(db, owned_scope, "YAML") == []
        revisions = (
            await db.scalars(
                select(UserMemoryRevision).where(
                    UserMemoryRevision.memory_id == record_id
                )
            )
        ).all()
        assert [entry.status for entry in revisions] == [
            "candidate",
            "verified",
            "deleted",
        ]


@pytest.mark.asyncio
async def test_chat_runtime_context_only_receives_verified_memory_for_the_current_owner(
    memory_http, chat_db, monkeypatch
):
    http, csrf = memory_http
    path, turn = await source(
        chat_db, 1, "TypeScript examples should use the terminal."
    )
    payload = {"turn_id": turn, "quote": "TypeScript examples should use the terminal"}
    record_id = (
        await http.post(path + "/memories", json=payload, headers=csrf)
    ).json()["id"]
    requests = []

    async def run(**kwargs):
        requests.append(kwargs["messages"])
        return SimpleNamespace(
            messages=[{"role": "assistant", "content": "Fixture answer"}],
            finish_reason="stop",
        )

    async def emit(event):
        raise AssertionError(event)

    monkeypatch.setattr(
        chat_service, "get_platform_runtime", lambda: SimpleNamespace(run=run)
    )
    admission = chat_service.TurnAdmission(
        id=str(uuid4()),
        conversation_id=path.rsplit("/", 1)[-1],
        user_id=1,
        username="owner",
        repository=None,
        repository_id=None,
        messages=[{"role": "user", "content": "Show me a TypeScript example."}],
    )
    assert (await chat_service._run_chat(admission, emit))[0] == "Fixture answer"
    assert not any("use the terminal" in item["content"] for item in requests[-1])
    decision = {
        "version": 1,
        "status": "verified",
        "content": "TypeScript snippets should target the terminal.",
    }
    assert (
        await http.patch(f"{path}/memories/{record_id}", json=decision, headers=csrf)
    ).status_code == 200
    await chat_service._run_chat(admission, emit)
    note = next(item for item in requests[-1] if decision["content"] in item["content"])
    assert note["role"] == "user"
    other_path, _ = await source(chat_db, 2, "Do not use my terminal.")
    await chat_service._run_chat(
        replace(
            admission,
            conversation_id=other_path.rsplit("/", 1)[-1],
            user_id=2,
            username="other",
        ),
        emit,
    )
    assert not any(decision["content"] in item["content"] for item in requests[-1])
