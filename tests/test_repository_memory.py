import asyncio
from datetime import timedelta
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
from backend.models.database import (
    AppConfig,
    RepositoryMemory,
    RepositoryMemoryExtraction,
    RepositoryMemoryMerge,
    RepositoryMemoryRevision,
)
from backend.models.service_execution_models import ServiceExecutionOwnership
from backend.services import repository_memory_service as memory
from backend.services.ai_reviewer.api_client import AIApiClient
from backend.services.repository_memory_service import (
    Candidate,
    MemoryMergeError,
    RepositoryMemoryService,
    merge_memories,
    project_memory_context,
    revise_memory,
    save_candidate,
)
from backend.webui.deps import generate_csrf_token, get_db


@pytest_asyncio.fixture
async def memory_sessions(monkeypatch, tmp_path):
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{(tmp_path / 'memory.db').as_posix()}",
        connect_args={"autocommit": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(RepositoryMemory.__table__.create)
        await conn.run_sync(RepositoryMemoryRevision.__table__.create)
        await conn.run_sync(RepositoryMemoryMerge.__table__.create)
        await conn.run_sync(RepositoryMemoryExtraction.__table__.create)
        await conn.run_sync(AppConfig.__table__.create)
        await conn.run_sync(ServiceExecutionOwnership.__table__.create)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(database, "async_session", sessions)
    yield sessions
    await engine.dispose()


@pytest_asyncio.fixture
async def project_memory_api(memory_sessions, monkeypatch):
    app = FastAPI()
    app.include_router(router)

    async def db_dependency():
        async with memory_sessions() as db:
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
        yield http, {"X-CSRF-Token": generate_csrf_token()}


async def _merge_fixture_entries(db):
    for repository, source, content in (
        (10, 1, "The manifest is authoritative."),
        (10, 2, "The manifest is obsolete."),
        (11, 1, "The manifest belongs to another repository."),
    ):
        await save_candidate(
            db,
            repository_id=repository,
            repository="owner/repository",  # Identical display name, distinct immutable IDs.
            source_kind="pull_request",
            source_id=source,
            source_number=42,
            source_revision=str(source) * 40,
            candidate=Candidate(
                content=content, evidence=f"Source {repository}/{source}."
            ),
        )
    await db.commit()
    return (
        await db.scalars(select(RepositoryMemory).order_by(RepositoryMemory.id))
    ).all()


@pytest.mark.asyncio
async def test_project_merge_keeps_sources_and_candidate_status(
    memory_sessions, project_memory_api
):
    http, csrf = project_memory_api
    async with memory_sessions() as db:
        retained, retired, private = await _merge_fixture_entries(db)
        assert await revise_memory(
            db,
            memory_id=retired.id,
            version=1,
            user_id=2,
            status="verified",
            content=retired.content,
        )
        await db.commit()

    endpoint = f"/memory/entries/{retained.id}"
    result = await http.post(
        endpoint + "/merge-candidates",
        headers=csrf,
        json={"repository_id": "10", "q": "manifest"},
    )
    assert result.status_code == 200 and result.headers["cache-control"] == "no-store"
    assert [item["id"] for item in result.json()["items"]] == [retired.id]
    body = {
        "repository_id": "10",
        "retained_version": 1,
        "retired_id": retired.id,
        "retired_version": 2,
        "reason": "Prefer the current source because the earlier rule is outdated.",
    }
    assert (await http.post(endpoint + "/merge", json=body)).status_code == 422
    denied = await http.post(
        endpoint + "/merge", headers={**csrf, "x-role": "admin"}, json=body
    )
    assert denied.status_code == 403
    malformed = await http.post(
        endpoint + "/merge", headers=csrf, json={**body, "reason": "secret-value" * 45}
    )
    assert malformed.status_code == 422 and "secret-value" not in malformed.text
    cross_scope = await http.post(
        endpoint + "/merge",
        headers=csrf,
        json={**body, "retired_id": private.id, "retired_version": 1},
    )
    assert cross_scope.status_code == 404
    stale = await http.post(
        endpoint + "/merge", headers=csrf, json={**body, "retired_version": 1}
    )
    assert stale.status_code == 409
    accepted = await http.post(endpoint + "/merge", headers=csrf, json=body)
    assert accepted.status_code == 200, accepted.text
    replay = await http.post(endpoint + "/merge", headers=csrf, json=body)
    assert replay.status_code == 409
    stale_retained = await http.post(
        endpoint + "/merge", headers=csrf, json={**body, "retired_version": 3}
    )
    assert stale_retained.status_code == 409

    kept = (await http.get(endpoint)).json()
    old = (await http.get(f"/memory/entries/{retired.id}")).json()
    assert kept["content"] == retained.content and kept["status"] == "candidate"
    assert old["content"] == retired.content and old["status"] == "merged"
    assert kept["evidence"] == retained.evidence and old["evidence"] == retired.evidence
    assert kept["source_revision"] == retained.source_revision
    assert old["source_revision"] == retired.source_revision
    assert [rev["version"] for rev in kept["history"]] == [2, 1]
    assert [rev["version"] for rev in old["history"]] == [3, 2, 1]
    assert (
        kept["history"][0]["actor_user_id"] == old["history"][0]["actor_user_id"] == 7
    )
    assert kept["history"][0]["merge"] == {
        "retained": True,
        "peer_id": retired.id,
        "peer_version": 3,
        "peer_source_kind": "pull_request",
        "peer_source_number": 42,
        "reason": body["reason"],
    }
    assert old["history"][0]["merge"]["peer_version"] == 2
    assert old["history"][0]["merge"]["retained"] is False
    async with memory_sessions() as db:
        assert await project_memory_context(db, 10, "manifest") == ""
    revive = await http.patch(
        f"/memory/entries/{retired.id}",
        headers=csrf,
        json={"version": 3, "status": "verified", "content": retired.content},
    )
    assert revive.status_code == 409
    verified = await http.patch(
        endpoint,
        headers=csrf,
        json={"version": 2, "status": "verified", "content": retained.content},
    )
    assert verified.status_code == 200
    async with memory_sessions() as db:
        assert (
            await project_memory_context(db, 10, "manifest")
            == f"- [pull_request #42] {retained.content}"
        )


@pytest.mark.asyncio
async def test_project_merge_rolls_back_both_cas_and_revisions_on_second_failure(
    memory_sessions,
):
    async with memory_sessions() as db:
        retained, retired, _ = await _merge_fixture_entries(db)
        await db.execute(
            text(
                f"CREATE TRIGGER reject_second_update BEFORE UPDATE ON repository_memories "
                f"WHEN NEW.id = {retired.id} AND NEW.status = 'merged' BEGIN SELECT RAISE(IGNORE); END"
            )
        )
        args = {
            "repository_id": 10,
            "retained_id": retained.id,
            "retained_version": 1,
            "retired_id": retired.id,
            "retired_version": 1,
            "user_id": 7,
            "reason": "The retained note matches current requirements.",
        }
        with pytest.raises(MemoryMergeError, match="memory_version_conflict"):
            await merge_memories(db, **args)
        await db.commit()  # A caller can continue without committing half a merge.
        await db.refresh(retained)
        await db.refresh(retired)
        assert (retained.version, retired.version) == (1, 1)
        assert (retained.status, retired.status) == ("candidate", "candidate")
        assert (await db.scalars(select(RepositoryMemoryMerge))).all() == []
        revisions = await db.scalars(select(RepositoryMemoryRevision.version))
        assert set(revisions) == {1}

        # An expired record cannot be merged into the current record either.
        await db.execute(
            update(RepositoryMemory)
            .where(RepositoryMemory.id == retired.id)
            .values(expires_at=now_utc() - timedelta(seconds=1))
        )
        with pytest.raises(MemoryMergeError, match="memory_merge_unavailable"):
            await merge_memories(db, **args)
        await db.rollback()
        await db.execute(text("DROP TRIGGER reject_second_update"))
        await db.commit()

        await merge_memories(db, **args)
        await db.rollback()  # The merge belongs to the caller's transaction.
        await db.refresh(retained)
        await db.refresh(retired)
        assert (retained.version, retired.version) == (1, 1)
        assert (await db.scalars(select(RepositoryMemoryMerge))).all() == []


@pytest.mark.asyncio
async def test_memory_isolation_dedup_and_versioned_verification(memory_sessions):
    async with memory_sessions() as db:
        source = {
            "repository_id": 10,
            "repository": "owner/demo",
            "source_kind": "pull_request",
            "source_id": 7,
            "source_number": 42,
            "source_revision": "a" * 40,
            "candidate": Candidate(
                content="Build artifacts must include the package manifest.",
                evidence="The archive is missing its package manifest.",
            ),
        }
        await save_candidate(db, **source)
        await save_candidate(db, **source)
        await save_candidate(db, **{**source, "source_id": 8})
        await db.commit()
        entry = (await db.scalars(select(RepositoryMemory))).one()
        assert await project_memory_context(db, 10, "manifest") == ""
        assert await revise_memory(
            db,
            memory_id=entry.id,
            version=1,
            user_id=2,
            status="verified",
            content=entry.content,
        )
        assert not await revise_memory(
            db, memory_id=entry.id, version=1, user_id=3, status="deleted", content=""
        )
        await db.commit()
        assert "[pull_request #42]" in await project_memory_context(db, 10, "manifest")
        assert await project_memory_context(db, 11, "manifest") == ""
        assert await project_memory_context(db, 10, "unrelated") == ""
        assert await revise_memory(
            db, memory_id=entry.id, version=2, user_id=2, status="deleted", content=""
        )
        await db.commit()
        assert await project_memory_context(db, 10, "manifest") == ""
        history = await db.scalars(
            select(RepositoryMemoryRevision).order_by(RepositoryMemoryRevision.version)
        )
        assert [(row.status, row.actor_user_id) for row in history] == [
            ("candidate", None),
            ("verified", 2),
            ("deleted", 2),
        ]


@pytest.mark.asyncio
async def test_memory_extraction_requires_source_evidence(memory_sessions, monkeypatch):
    responses = [
        '{"content":"Invalid claim","evidence":"Fabricated supporting excerpt"}',
        '{"content":"The package includes a manifest","evidence":"The build package includes a manifest"}',
    ]
    call = AsyncMock(
        side_effect=[
            SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=text))]
            )
            for text in responses
        ]
    )
    monkeypatch.setattr(AIApiClient, "call_with_retry", call)
    service = RepositoryMemoryService()
    arguments = {
        "repo": SimpleNamespace(id=10),
        "repo_full_name": "owner/demo",
        "review_result": {"summary": "The build package includes a manifest."},
        "review_id": 10,
        "pr": SimpleNamespace(number=20, head=SimpleNamespace(sha="a" * 40)),
    }
    await service.reflect(**arguments)
    async with memory_sessions() as db:
        assert (await db.scalars(select(RepositoryMemory))).all() == []
    await service.reflect(**arguments)
    assert call.await_count == 1
    arguments["review_id"] = 11
    await service.reflect(**arguments)
    await service.reflect(**arguments)
    assert call.await_count == 2
    assert call.await_args.kwargs["role"] == "summary"
    async with memory_sessions() as db:
        entry = (await db.scalars(select(RepositoryMemory))).one()
        assert entry.content == "The package includes a manifest"
        assert entry.status == "candidate"


@pytest.mark.asyncio
async def test_recovery_fences_the_result_of_an_expired_memory_claim(
    memory_sessions, monkeypatch
):
    clock = [now_utc()]
    monkeypatch.setattr(memory, "now_utc", lambda: clock[0])
    first_claim = asyncio.Event()
    release_first = asyncio.Event()
    attempts = []

    async def propose(evidence):
        attempts.append(evidence)
        if len(attempts) == 1:
            first_claim.set()
            await release_first.wait()
            return Candidate(content="stale claim output", evidence=evidence)
        return Candidate(content="recovered claim output", evidence=evidence)

    monkeypatch.setattr(memory, "_propose", propose)
    async with memory_sessions() as db:
        job_id = await memory._admit_memory_extraction(
            db,
            evidence="Archive manifest exists.",
            repository_id=10,
            repository="owner/demo",
            source_kind="issue",
            source_id=2,
            source_number=8,
            source_revision=None,
        )
        await db.commit()

    stale = asyncio.create_task(memory.process_memory_extraction(job_id))
    await asyncio.wait_for(first_claim.wait(), timeout=5)
    await memory.process_memory_extraction(job_id)
    assert len(attempts) == 1
    clock[0] += timedelta(seconds=memory._CLAIM_SECONDS + 1)
    await memory.process_memory_extraction(job_id)
    release_first.set()
    await asyncio.wait_for(stale, timeout=5)

    async with memory_sessions() as db:
        job = await db.get(RepositoryMemoryExtraction, job_id)
        assert (job.status, job.attempts, job.claim_token, job.evidence) == (
            "ready",
            2,
            None,
            None,
        )
        record = await db.scalar(select(RepositoryMemory))
        assert record.content == "recovered claim output"
