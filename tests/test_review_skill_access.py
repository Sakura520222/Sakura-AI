"""Tests for explicit, digest-bound use of installed passive Skill text."""

import asyncio
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.models import database as db_module
from backend.models.agent_skill_models import AgentSkill
from backend.models.database import AppConfig, Base
from backend.services.agent_team.review_skill_access import (
    ReviewSkillAccess,
    ReviewSkillGrant,
    ReviewSkillReader,
    ReviewSkillResource,
    persisted_review_access,
    review_skill_context,
    set_review_skill_access,
)
from backend.services.agent_team.skill_service import AgentSkillService

SKILL = b"---\nname: Review Guidance\nallowed-tools: []\n---\n\nCheck boundary cases.\n"
REPO = ReviewSkillResource("github.com", 42, "pr_review")


@pytest_asyncio.fixture
async def skills(tmp_path, monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(
            lambda sync: Base.metadata.create_all(
                sync,
                tables=[AgentSkill.__table__, AppConfig.__table__],
            )
        )
    session = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db_module, "async_session", session)
    service = AgentSkillService(root=tmp_path / "skills")
    async with session() as db:
        skill = await service.install_from_upload(
            db, SKILL, filename="SKILL.md", created_by="admin"
        )
        db.add(AppConfig(key_name="agent_team_skills_enabled", key_value="true"))
        await db.commit()
    try:
        yield SimpleNamespace(
            session=session,
            service=service,
            skill=skill,
            reader=ReviewSkillReader(service),
        )
    finally:
        await engine.dispose()


async def grant(skills, *workflows):
    async with skills.session() as db:
        skill = await db.get(AgentSkill, skills.skill.id)
        assert skill is not None
        await set_review_skill_access(
            db,
            skill,
            ReviewSkillAccess(
                content_hash=skill.content_hash,
                grants=[
                    ReviewSkillGrant(repository_id=42, workflow=workflow)
                    for workflow in workflows
                ],
            ),
        )
        await db.commit()


@pytest.mark.asyncio
async def test_same_registry_applies_exact_repo_and_workflow_grants(skills):
    slug = skills.skill.slug
    issue = replace(REPO, workflow="issue_analysis")
    assert await skills.reader.read(REPO, slug) is None
    await grant(skills, "pr_review")
    assert await skills.reader.read(REPO, slug) == SKILL.decode()
    assert await skills.reader.read(issue, slug) is None
    assert await skills.reader.read(replace(REPO, repository_id=43), slug) is None
    assert (
        await skills.reader.read(
            replace(REPO, source_system_instance="git.example"), slug
        )
        is None
    )
    assert await skills.reader.read(REPO, "../review-guidance") is None
    await grant(skills, "issue_analysis")
    assert await skills.reader.read(REPO, slug) is None
    assert await skills.reader.read(issue, slug) == SKILL.decode()


@pytest.mark.asyncio
async def test_model_context_reloads_and_checks_role_specific_grants(
    skills, monkeypatch
):
    from backend.services.agent_team import review_skill_access

    monkeypatch.setattr(review_skill_access, "ReviewSkillReader", lambda: skills.reader)
    source = {"source_system_instance": "github.com", "repository_external_id": "42"}
    repository = SimpleNamespace(id=42)
    assert review_skill_context(source, SimpleNamespace(id=43), "pr_review") is None
    pr = review_skill_context(source, repository, "pr_review")
    issue = review_skill_context(source, repository, "issue_analysis")
    assert await pr() is None and await issue() is None
    await grant(skills, "pr_review", "issue_analysis")
    assert "Check boundary cases." in await pr()
    assert "Check boundary cases." in await issue()
    await grant(skills, "issue_analysis")
    assert await pr() is None
    assert "Check boundary cases." in await issue()


@pytest.mark.asyncio
async def test_recheck_refuses_mid_read_revocation(skills, monkeypatch):
    await grant(skills, "pr_review")
    ready = asyncio.Event()
    release = asyncio.Event()
    original = skills.reader._admit

    async def hold_admission(resource, slug):
        admitted = await original(resource, slug)
        if not ready.is_set():
            ready.set()
            await release.wait()
        return admitted

    monkeypatch.setattr(skills.reader, "_admit", hold_admission)
    read = asyncio.create_task(skills.reader.read(REPO, skills.skill.slug))
    try:
        await ready.wait()
        await grant(skills)
    finally:
        release.set()
    assert await read is None


@pytest.mark.asyncio
async def test_provider_context_revalidates_loaded_text_as_a_group(skills, monkeypatch):
    await grant(skills, "pr_review")
    original = skills.reader._read_installed

    async def revoke_after_read(*args):
        content = await original(*args)
        assert content is not None
        await grant(skills)
        return content

    monkeypatch.setattr(skills.reader, "_read_installed", revoke_after_read)
    assert await skills.reader.read_request_context(REPO) is None


@pytest.mark.asyncio
async def test_digest_disable_and_reinstall_are_fail_closed(skills):
    await grant(skills, "pr_review")
    path = Path(skills.skill.install_path)
    path.write_bytes(SKILL + b"Unregistered modification.\n")
    assert await skills.reader.read(REPO, skills.skill.slug) is None
    path.write_bytes(SKILL)
    async with skills.session() as db:
        original = await db.get(AgentSkill, skills.skill.id)
        original.enabled = 0
        await db.commit()
        assert await skills.reader.read(REPO, original.slug) is None
        restored = await skills.service.install_from_upload(
            db, SKILL, filename="SKILL.md"
        )
        assert persisted_review_access(restored) is None
    await grant(skills, "pr_review")
    async with skills.session() as db:
        global_switch = (
            await db.execute(
                select(AppConfig).where(
                    AppConfig.key_name == "agent_team_skills_enabled"
                )
            )
        ).scalar_one()
        global_switch.key_value = "false"
        await db.commit()
    assert await skills.reader.read(REPO, skills.skill.slug) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field,value",
    [
        ("source_type", "repository"),
        ("file_count", 2),
        ("allowed_tools", '["run_command"]'),
        ("allowed_tools", None),
        ("requires", "runtime requirement"),
    ],
)
async def test_executable_or_repository_skills_cannot_receive_review_grants(
    skills, field, value
):
    async with skills.session() as db:
        registered = await db.get(AgentSkill, skills.skill.id)
        setattr(registered, field, value)
        with pytest.raises(ValueError, match="eligible"):
            await set_review_skill_access(
                db,
                registered,
                ReviewSkillAccess(
                    content_hash=registered.content_hash,
                    grants=[ReviewSkillGrant(repository_id=42, workflow="pr_review")],
                ),
            )
        assert registered.review_access is None


@pytest.mark.asyncio
async def test_registered_text_cannot_resolve_outside_the_skills_root(skills, tmp_path):
    await grant(skills, "pr_review")
    outside = tmp_path / "other" / "SKILL.md"
    outside.parent.mkdir()
    outside.write_bytes(SKILL)
    async with skills.session() as db:
        registered = await db.get(AgentSkill, skills.skill.id)
        registered.install_path = str(outside)
        await db.commit()
    assert await skills.reader.read(REPO, skills.skill.slug) is None
