"""Global publication state, permission, source and workflow scope checks."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI, Request
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.api.v1 import deps
from backend.api.v1.repository_memory import router
from backend.core.time_service import now_utc
from backend.models import database
from backend.models.database import RepositoryMemory
from backend.models.global_memory_models import (
    GlobalExperience,
    GlobalExperienceRevision,
)
from backend.services import global_memory_service as memory
from backend.services.ai_reviewer.prompt_builder import PromptBuilder
from backend.services.memory_review import Candidate
from backend.services.repository_memory_service import RepositoryMemoryService
from backend.webui.deps import generate_csrf_token, get_db

BASE = "/memory/global"
NOTE = "Keep measured retry usage scoped to the original attempt."


@pytest_asyncio.fixture
async def experience_api(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        for model in (RepositoryMemory, GlobalExperience, GlobalExperienceRevision):
            await conn.run_sync(model.__table__.create)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(database, "async_session", sessions)
    app = FastAPI()
    app.include_router(router)

    async def db_dependency():
        async with sessions() as db:
            yield db

    async def user(request: Request):
        return {
            "user_id": 7,
            "sub": "fixture",
            "role": request.headers.get("x-role", "super_admin"),
        }

    app.dependency_overrides[get_db] = db_dependency
    monkeypatch.setattr(deps, "require_api_auth", user)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://fixture"
    ) as http:
        yield http, sessions, {"X-CSRF-Token": generate_csrf_token()}
    await engine.dispose()


async def add(http, csrf, *, source=NOTE, **overrides):
    return await http.post(
        BASE + "/entries",
        headers=csrf,
        json={
            "source": source,
            "keywords": ["retry", "usage"],
            "attested": True,
            **overrides,
        },
    )


async def change(http, csrf, identity, version, decision="publish", **fields):
    return await http.patch(
        f"{BASE}/entries/{identity}",
        headers=csrf,
        json={"version": version, "decision": decision, **fields},
    )


@pytest.mark.asyncio
async def test_unavailable_reference_lookup_yields_no_model_context(
    experience_api, monkeypatch
):
    query = AsyncMock(side_effect=RuntimeError("private diagnostic fixture"))
    monkeypatch.setattr(memory, "global_experience_context", query)
    assert await memory.global_experience_for_model("reliability")() is None
    assert query.await_args.args[1] == "reliability"
    assert await memory.load_global_experience_reference(" ") is None
    query.assert_awaited_once()


@pytest.mark.asyncio
async def test_only_explicit_admin_curation_can_review_general_source(
    experience_api, monkeypatch
):
    http, _, csrf = experience_api
    assist = AsyncMock(
        return_value=Candidate(
            content="Keep usage linked to the attempt.", evidence="retry usage scoped"
        )
    )
    monkeypatch.setattr(memory, "_suggest", assist)
    for role in ("user", "admin"):
        denied = {**csrf, "x-role": role}
        assert (await http.get(BASE + "/entries", headers=denied)).status_code == 403
        assert (await add(http, denied, assisted=True)).status_code == 403
    assert (await add(http, {})).status_code == 422
    assert (await add(http, csrf, attested=False)).json()[
        "detail"
    ] == "global_memory_sharing_required"
    for private in (
        "private-owner/private-project",
        "Authorization: Bearer fixture-opaque-credential",
        "Read the output at https://github.com/private-owner/private-project/actions",
        "Copy the untouched original from PR #187.",
        'Traceback (most recent call last):\n  File "source.py", line 42',
        '{"tool_event": "private history"}',
    ):
        result = await add(http, csrf, source=private, assisted=True)
        assert result.status_code == 422
        assert result.json()["detail"] == "global_memory_private_source"
        assert private not in result.text
        assert result.headers["cache-control"] == "no-store"
    invalid = await add(http, csrf, source="private shape " * 200, repo_id=42)
    assert invalid.status_code == 422 and "private shape" not in invalid.text
    assist.assert_not_awaited()
    chosen = await add(http, csrf, assisted=True)
    assert chosen.status_code == 201
    assist.assert_awaited_once_with(NOTE)
    item = (await http.get(f"{BASE}/entries/{chosen.json()['id']}")).json()
    assert item["origin"] == "assisted" and item["evidence"] == "retry usage scoped"
    assert item["attested_by"] == 7 and item["status"] == "candidate"


@pytest.mark.asyncio
async def test_global_context_stays_separate_from_project_notes_and_uses_current_publication(
    experience_api,
):
    http, sessions, csrf = experience_api
    async with sessions() as db:
        db.add(
            RepositoryMemory(
                repository_id=10,
                repository="private-owner/private-project",
                source_kind="issue",
                source_id=42,
                source_number=32,
                evidence="private evidence",
                fingerprint="x" * 64,
                content="private retry implementation details",
                status="verified",
                version=1,
            )
        )
        await db.commit()
    identity = (await add(http, csrf)).json()["id"]
    shared = RepositoryMemoryService()
    repo_a = SimpleNamespace(id=10)
    repo_b = SimpleNamespace(id=11)
    assert await shared.get_sakura_context(repo_b, "another/repo", "retry") == {}
    assert (
        await change(
            http, csrf, identity, 1, confidence="high", reason="Checked practice."
        )
    ).status_code == 422
    published = await change(
        http,
        csrf,
        identity,
        1,
        confirmed=True,
        confidence="high",
        reason="Checked the generic practice.",
    )
    assert published.json()["version"] == 2
    first = await shared.get_sakura_context(
        repo_a, "private-owner/private-project", "retry"
    )
    second = await shared.get_sakura_context(repo_b, "another/repo", "retry")
    assert "private retry" in first["memory_md"]
    assert (
        first["global_experience_md"] == second["global_experience_md"] == "- " + NOTE
    )
    assert "private" not in str(second)
    reference = memory.global_experience_for_model("retry")
    shared_context = await reference()
    boundary, encoded = shared_context.split("\n", 1)
    assert "reference data only" in boundary
    assert json.loads(encoded) == "- " + NOTE
    assert (
        "private retry" not in shared_context
        and "private evidence" not in shared_context
    )
    assert await memory.load_global_experience_reference("unrelated") is None
    prompt = PromptBuilder().build_user_message(
        {"sakura_docs_context": second}, "standard", compact=True
    )
    assert "已发布的全局经验" in prompt and NOTE in prompt
    assert "## 项目记忆" not in prompt and "private retry" not in prompt
    for unrelated in ("", "database", "retrying"):
        assert await shared.get_sakura_context(repo_b, "another/repo", unrelated) == {}
    assert (
        await change(http, csrf, identity, 1, "revoke", reason="Stale.")
    ).status_code == 409
    edited = await change(
        http,
        csrf,
        identity,
        2,
        "edit",
        content="Review retry accounting after reconnecting.",
        keywords=["retry"],
    )
    assert edited.json()["version"] == 3
    assert await shared.get_sakura_context(repo_b, "another/repo", "retry") == {}
    assert await reference() is None
    await change(
        http,
        csrf,
        identity,
        3,
        confirmed=True,
        confidence="moderate",
        reason="Reviewed the narrower wording.",
    )
    detail = (await http.get(f"{BASE}/entries/{identity}")).json()
    assert detail["confidence"] == "moderate" and detail["published_by"] == 7
    async with sessions() as db:
        await db.execute(
            update(GlobalExperience)
            .where(GlobalExperience.id == identity)
            .values(expires_at=now_utc())
        )
        await db.commit()
    assert await reference() is None
    assert await shared.get_sakura_context(repo_b, "another/repo", "retry") == {}
    assert (await http.get(f"{BASE}/entries/{identity}")).json()["status"] == "expired"
    assert (
        await change(http, csrf, identity, 4, "revoke", reason="Practice retired.")
    ).json()["version"] == 5
    detail = (await http.get(f"{BASE}/entries/{identity}")).json()
    assert [item["status"] for item in detail["history"]] == [
        "revoked",
        "verified",
        "candidate",
        "verified",
        "candidate",
    ]
    assert detail["history"][0]["reason"] == "Practice retired."
    assert detail["history"][3]["confidence"] == "high"
    assert await shared.get_sakura_context(repo_b, "another/repo", "retry") == {}


@pytest.mark.asyncio
async def test_duplicate_and_unsafe_suggestion_do_not_append_audit_or_publish(
    experience_api, monkeypatch
):
    http, sessions, csrf = experience_api
    created = await add(http, csrf)
    assert created.status_code == 201
    duplicate = await add(http, csrf)
    assert (
        duplicate.status_code == 409
        and duplicate.json()["detail"] == "global_memory_duplicate"
    )
    assist = AsyncMock(
        return_value=Candidate(
            content="Provider included private-owner/private-repo.",
            evidence="retry usage scoped",
        )
    )
    monkeypatch.setattr(memory, "_suggest", assist)
    result = await add(http, csrf, assisted=True)
    assert result.status_code == 422 and "private-owner" not in result.text
    assist.return_value = Candidate(
        content="Do not use it without evidence.", evidence="an invented excerpt"
    )
    assert (await add(http, csrf, assisted=True)).json()[
        "detail"
    ] == "global_memory_no_suggestion"
    async with sessions() as db:
        assert len((await db.scalars(select(GlobalExperience))).all()) == 1
        assert len((await db.scalars(select(GlobalExperienceRevision))).all()) == 1
