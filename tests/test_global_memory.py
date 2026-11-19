"""Global publication state, permission, source and workflow scope checks."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI, Request
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.api.v1 import deps
from backend.api.v1.repository_memory import router
from backend.core.time_service import now_utc
from backend.models import database
from backend.models.database import RepositoryMemory
from backend.models.global_memory_models import (
    GlobalExperience,
    GlobalExperienceMerge,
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
    engine = create_async_engine(
        "sqlite+aiosqlite://", connect_args={"autocommit": False}
    )
    async with engine.begin() as conn:
        for model in (
            RepositoryMemory,
            GlobalExperience,
            GlobalExperienceRevision,
            GlobalExperienceMerge,
        ):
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
            "user_id": int(request.headers.get("x-actor", "7")),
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


async def publish(http, csrf, identity, *, days=180):
    result = await change(
        http,
        csrf,
        identity,
        1,
        confirmed=True,
        confidence="high",
        reason="Reviewed general evidence.",
        days=days,
    )
    assert result.status_code == 200, result.text
    return result.json()["version"]


async def merge(
    http, csrf, kept, retired, *, kept_version=2, retired_version=2, **fields
):
    return await http.post(
        f"{BASE}/entries/{kept}/merge",
        headers=csrf,
        json={
            "retained_version": kept_version,
            "retired_id": retired,
            "retired_version": retired_version,
            "reason": "The retained practice reflects the current evidence.",
            "confirmed": True,
            **fields,
        },
    )


@pytest.mark.asyncio
async def test_merge_links_both_versions_without_changing_publication_authority(
    experience_api,
):
    http, sessions, csrf = experience_api
    obsolete = "Keep aggregate retry totals across disconnected operations."
    kept = (await add(http, csrf)).json()["id"]
    retired = (await add(http, csrf, source=obsolete)).json()["id"]
    await publish(http, csrf, kept, days=28)
    await publish(http, csrf, retired, days=60)
    kept_url = f"{BASE}/entries/{kept}"
    snapshot = (await http.get(kept_url)).json()
    for role in ("user", "admin"):
        assert (
            await merge(http, {**csrf, "x-role": role}, kept, retired)
        ).status_code == 403
        assert (await http.get(kept_url, headers={"x-role": role})).status_code == 403
    assert (await merge(http, {}, kept, retired)).status_code == 422
    assert (await merge(http, csrf, kept, kept)).status_code == 422
    assert (await merge(http, csrf, kept, retired, confirmed=False)).status_code == 422
    private = "Authorization: Bearer opaque-fixture-value"
    bad_reason = await merge(http, csrf, kept, retired, reason=private)
    assert bad_reason.status_code == 422 and private not in bad_reason.text
    for stale in ({"kept_version": 1}, {"retired_version": 1}):
        result = await merge(http, csrf, kept, retired, **stale)
        assert (
            result.status_code == 409
            and result.json()["detail"] == "global_memory_conflict"
        )
    accepted = await merge(http, {**csrf, "x-actor": "11"}, kept, retired)
    assert accepted.status_code == 200 and accepted.json() == {"id": kept, "version": 3}
    assert accepted.headers["cache-control"] == "no-store"
    assert (await merge(http, csrf, kept, retired)).status_code == 409
    current = (await http.get(kept_url)).json()
    revoked = (await http.get(f"{BASE}/entries/{retired}")).json()
    preserved = (
        "content",
        "keywords",
        "confidence",
        "attested_by",
        "attested_at",
        "evidence",
        "published_by",
        "published_at",
        "expires_at",
    )
    assert {key: current[key] for key in preserved} == {
        key: snapshot[key] for key in preserved
    }
    assert current["status"] == "verified" and revoked["status"] == "revoked"
    assert current["history"][0]["merge"] == {
        "retained": True,
        "other_id": retired,
        "other_version": 3,
    }
    assert revoked["history"][0]["merge"] == {
        "retained": False,
        "other_id": kept,
        "other_version": 3,
    }
    assert (
        current["history"][0]["actor_user_id"]
        == revoked["history"][0]["actor_user_id"]
        == 11
    )
    assert current["history"][0]["reason"] == revoked["history"][0]["reason"]
    assert revoked["history"][1]["status"] == "verified"
    assert (
        revoked["published_by"]
        is revoked["published_at"]
        is revoked["expires_at"]
        is None
    )
    async with sessions() as db:
        assert (await db.get(GlobalExperience, kept)).published_version == 3
        assert (await db.get(GlobalExperience, retired)).published_version is None
        assert await memory.global_experience_context(db, "retry") == "- " + NOTE
    assert obsolete not in (await memory.load_global_experience_reference("retry"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "state", ["candidate", "expired", "unattested", "stale_pointer", "private_source"]
)
async def test_merge_cannot_promote_unpublished_or_inadmissible_experience(
    experience_api, state
):
    http, sessions, csrf = experience_api
    kept = (await add(http, csrf)).json()["id"]
    retired = (await add(http, csrf, source="Keep separate retry records.")).json()[
        "id"
    ]
    await publish(http, csrf, retired)
    kept_version = 1
    if state in ("expired", "stale_pointer"):
        kept_version = await publish(http, csrf, kept)
    overrides = {
        "expired": {"expires_at": now_utc()},
        "unattested": {"attested_by": 0},
        "stale_pointer": {
            "published_version": 3
        },  # Must not become current after increment.
        "private_source": {"evidence": "https://github.com/owner/private-fixture"},
    }
    if state in overrides:
        async with sessions() as db:
            await db.execute(
                update(GlobalExperience)
                .where(GlobalExperience.id == kept)
                .values(**overrides[state])
            )
            await db.commit()
    result = await merge(http, csrf, kept, retired, kept_version=kept_version)
    assert "private-fixture" not in result.text
    if state in ("candidate", "expired"):
        assert result.status_code == 200
        detail = (await http.get(f"{BASE}/entries/{kept}")).json()
        assert detail["status"] == state
        assert await memory.load_global_experience_reference("retry") is None
    else:
        assert result.status_code == (422 if state == "private_source" else 409)
        async with sessions() as db:
            assert (await db.get(GlobalExperience, kept)).version == kept_version
            assert (await db.get(GlobalExperience, retired)).status == "verified"
            assert (await db.scalars(select(GlobalExperienceMerge))).all() == []


@pytest.mark.asyncio
async def test_global_merge_rolls_back_first_update_if_second_cas_fails(experience_api):
    http, sessions, csrf = experience_api
    kept = (await add(http, csrf)).json()["id"]
    retired = (await add(http, csrf, source="A competing retry practice.")).json()["id"]
    async with sessions() as db:
        await db.execute(
            text(
                f"CREATE TRIGGER ignore_merge_update BEFORE UPDATE ON global_experiences WHEN NEW.id = {retired} AND NEW.status = 'revoked' BEGIN SELECT RAISE(IGNORE); END"
            )
        )
        await db.commit()
        with pytest.raises(
            memory.GlobalExperienceError, match="global_memory_conflict"
        ):
            await memory.merge_experiences(
                db,
                retained_id=kept,
                retained_version=1,
                retired_id=retired,
                retired_version=1,
                actor=7,
                reason="Checked the retained practice.",
            )
        await db.commit()  # The caller can continue without saving a partial merge.
    async with sessions() as db:
        assert [
            (row.id, row.status, row.version)
            for row in await db.scalars(
                select(GlobalExperience).order_by(GlobalExperience.id)
            )
        ] == [(kept, "candidate", 1), (retired, "candidate", 1)]
        assert (await db.scalars(select(GlobalExperienceMerge))).all() == []
        assert set(await db.scalars(select(GlobalExperienceRevision.version))) == {1}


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
