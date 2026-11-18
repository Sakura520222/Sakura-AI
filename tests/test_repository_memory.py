from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.models import database
from backend.models.database import RepositoryMemory, RepositoryMemoryRevision
from backend.services.ai_reviewer.api_client import AIApiClient
from backend.services.repository_memory_service import (
    Candidate,
    RepositoryMemoryService,
    project_memory_context,
    revise_memory,
    save_candidate,
)


@pytest_asyncio.fixture
async def memory_sessions(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(RepositoryMemory.__table__.create)
        await conn.run_sync(RepositoryMemoryRevision.__table__.create)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(database, "async_session", sessions)
    yield sessions
    await engine.dispose()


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
    await service.reflect(**arguments)
    assert call.await_count == 2
    assert call.await_args.kwargs["role"] == "summary"
    async with memory_sessions() as db:
        entry = (await db.scalars(select(RepositoryMemory))).one()
        assert entry.content == "The package includes a manifest"
        assert entry.status == "candidate"
