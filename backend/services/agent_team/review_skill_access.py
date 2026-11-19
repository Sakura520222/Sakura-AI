"""Permission-checked text from the administrator's existing Skill registry."""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Literal

from loguru import logger
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.core.config import get_settings
from backend.models import database as db_module
from backend.models.agent_skill_models import AgentSkill
from backend.models.database import AppConfig
from backend.services.agent_team.repository_context import RepositoryContext
from backend.services.agent_team.skill_scope import SkillRestriction
from backend.services.agent_team.skill_service import (
    SKILL_FILE_NAME,
    AgentSkillService,
    normalize_skill_slug,
)

ReviewWorkflow = Literal["pr_review", "issue_analysis"]
_MAX_REVIEW_GUIDANCE_BYTES = 16 * 1024


class ReviewSkillGrant(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    repository_id: int = Field(gt=0, le=2**63 - 1)
    workflow: ReviewWorkflow


class ReviewSkillAccess(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    content_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    grants: list[ReviewSkillGrant] = Field(max_length=100)


@dataclass(frozen=True)
class ReviewSkillResource:
    source_system_instance: str
    repository_id: int
    workflow: ReviewWorkflow


@dataclass(frozen=True)
class _AdmittedSkill:
    id: int
    slug: str
    install_path: str
    content_hash: str


def persisted_review_access(skill: AgentSkill) -> ReviewSkillAccess | None:
    if skill.review_access is None:
        return None
    try:
        access = ReviewSkillAccess.model_validate_json(skill.review_access)
    except ValidationError:
        return None
    return access if access.content_hash == skill.content_hash else None


def _passive(skill: AgentSkill) -> bool:
    if (
        skill.source_type not in {"upload", "github", "builtin"}
        or skill.file_count != 1
        or skill.requires
        or skill.arguments not in {None, "", "[]"}
    ):
        return False
    try:
        return (
            SkillRestriction.from_metadata(skill.allowed_tools)
            == SkillRestriction.deny()
        )
    except ValueError:
        return False


async def set_review_skill_access(
    db: AsyncSession, skill: AgentSkill, access: ReviewSkillAccess
) -> None:
    """Stage an explicit digest-bound administrator grant in the owning transaction."""
    grants = {(grant.repository_id, grant.workflow) for grant in access.grants}
    if len(grants) != len(access.grants):
        raise ValueError("Duplicate review Skill grants")
    if access.grants and (
        access.content_hash != skill.content_hash or not _passive(skill)
    ):
        raise ValueError("The installed Skill is no longer eligible for this grant")
    skill.review_access = access.model_dump_json() if access.grants else None
    await db.flush()


class ReviewSkillReader:
    """Read SKILL.md only, and only for the same installed content and review scope."""

    def __init__(self, skills: AgentSkillService | None = None) -> None:
        self.skills = skills or AgentSkillService()

    @staticmethod
    async def _admit(resource: ReviewSkillResource, slug: str) -> _AdmittedSkill | None:
        async with db_module.async_session() as db:
            configured = (
                await db.execute(
                    select(AppConfig.key_value).where(
                        AppConfig.key_name == "agent_team_skills_enabled"
                    )
                )
            ).scalar_one_or_none()
            if configured is None:
                enabled = get_settings().agent_team_skills_enabled
            else:
                enabled = configured.lower() in {"true", "1"}
            if not enabled:
                return None
            skill = (
                await db.execute(
                    select(AgentSkill).where(
                        AgentSkill.slug == slug, AgentSkill.enabled == 1
                    )
                )
            ).scalar_one_or_none()
            if skill is None or skill.slug != slug or not _passive(skill):
                return None
            access = persisted_review_access(skill)
            if access is None or not any(
                grant.repository_id == resource.repository_id
                and grant.workflow == resource.workflow
                for grant in access.grants
            ):
                return None
            return _AdmittedSkill(
                skill.id, skill.slug, skill.install_path, skill.content_hash
            )

    async def read(self, resource: ReviewSkillResource, slug: str) -> str | None:
        """Recheck the exact policy after the read, before returning installed text."""
        if (
            resource.source_system_instance != "github.com"
            or type(resource.repository_id) is not int
            or resource.repository_id <= 0
            or resource.workflow not in {"pr_review", "issue_analysis"}
            or not slug
            or slug != normalize_skill_slug(slug)
        ):
            return None
        try:
            admitted = await self._admit(resource, slug)
            if admitted is None:
                return None
            reader = RepositoryContext(
                await self.skills.resolve_root(fresh=True, create=False)
            )
            target = reader.relative(Path(admitted.install_path))
            if target != PurePosixPath(slug, SKILL_FILE_NAME):
                return None
            content = await asyncio.to_thread(
                reader.read_text, target, max_bytes=_MAX_REVIEW_GUIDANCE_BYTES
            )
            if (
                hashlib.sha256(content.encode("utf-8")).hexdigest()
                != admitted.content_hash
            ):
                return None
            if await self._admit(resource, slug) != admitted:
                return None
            return content
        except Exception as exc:
            logger.warning("Review Skill text read rejected: {}", type(exc).__name__)
            return None
