"""React browser fixture using the real configuration API and isolated SQLite.

Only the test runner imports this module. Production never mounts test auth.
External providers and deployment operations remain disabled by the base fixture.
"""

import asyncio
import json
import os
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import Request

from backend.api.v1 import (
    agent,
    agent_management,
    auth_webui,
    chat,
    console_data,
    notifications,
    personal_security,
    queue,
    runtime_catalog,
    scans,
    settings_webui,
    webui,
)
from backend.api.v1.deps import require_api_admin
from backend.core.ai_protocol.models import StopReason, UnifiedStreamEvent
from backend.core.config import get_settings
from backend.core.time_service import monotonic
from backend.models.agent_skill_models import AgentSkill
from backend.models.agent_team_models import (
    AgentTeamFeedback,
    AgentTeamIteration,
    AgentTeamMessage,
    AgentTeamPatchFile,
    AgentTeamSession,
    AgentTeamTask,
    AgentTeamToolCall,
    AgentTeamUserPrompt,
)
from backend.models.chat_models import (
    ChatAction,
    ChatConversation,
    ChatFollowup,
    ChatTurn,
    UserMemory,
    UserMemoryMerge,
    UserMemoryRevision,
)
from backend.models.database import (
    Base,
    RepositoryMemory,
    RepositoryMemoryMerge,
    RepositoryMemoryRevision,
    ReviewQueue,
)
from backend.models.global_memory_models import (
    GlobalExperience,
    GlobalExperienceMerge,
    GlobalExperienceRevision,
)
from backend.models.notification_models import NotificationLockoutRound
from backend.models.runtime_catalog_models import RuntimeArtifact, RuntimeSelection
from backend.models.scan_models import RepoScan, ScanFinding
from backend.models.service_execution_models import ServiceExecutionOwnership
from backend.services import (
    chat_service,
    chat_tools,
    mfa_lockout_service,
    webauthn_service,
)
from backend.services.agent_team.skill_service import AgentSkillService
from backend.services.agent_team.workspace_service import AgentTeamWorkspaceService
from backend.webui.routes import spa
from tests import config_center_app as fixture
from tests.config_center_app import admin, app, user
from tests.test_runtime_catalog import FakeHostRegistry, identity

_real_list_skills = AgentSkillService.list_skills
_COMMIT_CHAT = "b25efb6a-d31e-4cdf-93fa-daad5c823249"
_HELD_CHAT_MESSAGE = "Hold this reply while I revoke MCP access"
_release_chat_reply = asyncio.Event()
_COMMIT_TURN = "526fcf03-b53b-4ab2-a234-4f49737b0569"


class FixtureRedis:
    """Only WebAuthn/TOTP challenge and lockout keys; never a deployment Redis."""

    def __init__(self):
        self.values = {}

    async def setex(self, key, ttl, value):
        self.values[key] = (value, monotonic() + ttl)

    async def get(self, key):
        value, deadline = self.values.get(key, (None, 0))
        return value if deadline > monotonic() else None

    async def execute_command(self, command, key):
        assert command == "GETDEL"
        value = await self.get(key)
        self.values.pop(key, None)
        return value

    async def delete(self, *keys):
        for key in keys:
            self.values.pop(key, None)

    async def ttl(self, key):
        return max(-2, int(self.values.get(key, (None, 0))[1] - monotonic()))

    async def incr(self, key):
        value = int(await self.get(key) or 0) + 1
        self.values[key] = (value, self.values.get(key, (None, float("inf")))[1])
        return value

    async def expire(self, key, ttl):
        if key in self.values:
            self.values[key] = (self.values[key][0], monotonic() + ttl)


app.include_router(webui.router, prefix="/api/v1")
app.include_router(spa.router)
app.include_router(auth_webui.router, prefix="/api/v1")
app.include_router(personal_security.router, prefix="/api/v1")
app.include_router(notifications.router, prefix="/api/v1")
app.include_router(settings_webui.router, prefix="/api/v1")
app.include_router(agent.router, prefix="/api/v1")
app.include_router(agent_management.router, prefix="/api/v1")
app.include_router(scans.router, prefix="/api/v1")
app.include_router(queue.router, prefix="/api/v1")
app.include_router(console_data.router, prefix="/api/v1")
app.include_router(chat.router, prefix="/api/v1")
app.dependency_overrides[spa.require_app_session] = user
app.dependency_overrides[personal_security.security_user] = user
app.dependency_overrides[require_api_admin] = admin

_base_lifespan = app.router.lifespan_context


class BrowserChatRuntime:
    def available(self):
        return True

    async def run(self, *, messages, tools, invoke_model, **_kwargs):
        reply = await invoke_model(messages, tools)
        if reply.continue_with is not None:
            reply = await invoke_model(
                [*messages, reply.message, reply.continue_with], tools
            )
        return SimpleNamespace(messages=[reply.message], finish_reason="stop")


async def browser_chat_completion(_self, _messages, **_kwargs):
    async def chunks():
        content = _messages[-1]["content"]
        if isinstance(content, list):
            content = next(
                (item.get("text") for item in content if item.get("type") == "text"),
                None,
            )
        held = content == _HELD_CHAT_MESSAGE
        if held:
            _release_chat_reply.clear()
        yield UnifiedStreamEvent(type="text_delta", text="The browser fixture ")
        if held:
            await _release_chat_reply.wait()
        yield UnifiedStreamEvent(type="text_delta", text="received your message.")
        yield UnifiedStreamEvent(type="done", stop_reason=StopReason.END_TURN)

    return chunks()


@app.post("/__browser_fixture/release-chat-reply", include_in_schema=False)
async def release_chat_reply():
    _release_chat_reply.set()


def _agent_runtime_rows():
    rows = []
    for ident, title, owner, current_round, verified_round in (
        (74511, "Verified cloud task", "USER", 2, 2),
        (74512, "Cloud task awaiting verification", "another-owner", 3, 2),
        (74513, "Legacy agent task", "user", 0, None),
    ):
        rows.append(
            AgentTeamTask(
                id=ident,
                title=title,
                source_type="manual_issue" if verified_round is None else "cloud",
                status="queued"
                if verified_round is not None and current_round > verified_round
                else "completed",
                started_by=owner,
                execution_round=current_round,
                repo_full_name="owner/browser-fixture",
                repo_owner="owner",
                repo_name="browser-fixture",
                base_branch="main",
                billing_operation_id="browser-private-operation",
                workspace_path="browser-private-workspace",
            )
        )
        if verified_round is not None:
            rows.append(
                AgentTeamSession(
                    task_id=ident,
                    iteration_number=0,
                    role_name="harness_control",
                    status="completed",
                    result_payload=json.dumps(
                        {
                            "schema": 1,
                            "backend": "pi",
                            "version": "1.5.2",
                            "protocol": 1,
                            "execution_round": verified_round,
                            "resume_count": 0,
                            "checkpoint_session_id": ident,
                            "operation_id": "browser-private-operation",
                            "ownership_token": "browser-private-lease",
                            "workspace_identity": "browser-private-fingerprint",
                        }
                    ),
                )
            )
    return rows


@asynccontextmanager
async def browser_lifespan(application):
    async with _base_lifespan(application):
        async with fixture.engine.begin() as connection:
            await connection.run_sync(
                lambda conn: Base.metadata.create_all(
                    conn,
                    tables=[
                        AgentSkill.__table__,
                        AgentTeamTask.__table__,
                        AgentTeamSession.__table__,
                        AgentTeamMessage.__table__,
                        AgentTeamToolCall.__table__,
                        AgentTeamIteration.__table__,
                        AgentTeamPatchFile.__table__,
                        AgentTeamFeedback.__table__,
                        AgentTeamUserPrompt.__table__,
                        RepoScan.__table__,
                        ScanFinding.__table__,
                        ReviewQueue.__table__,
                        RepositoryMemory.__table__,
                        RepositoryMemoryRevision.__table__,
                        RepositoryMemoryMerge.__table__,
                        GlobalExperience.__table__,
                        GlobalExperienceRevision.__table__,
                        GlobalExperienceMerge.__table__,
                        ChatConversation.__table__,
                        ChatTurn.__table__,
                        ChatFollowup.__table__,
                        UserMemory.__table__,
                        UserMemoryRevision.__table__,
                        UserMemoryMerge.__table__,
                        ChatAction.__table__,
                        ServiceExecutionOwnership.__table__,
                        NotificationLockoutRound.__table__,
                        RuntimeArtifact.__table__,
                        RuntimeSelection.__table__,
                    ],
                )
            )
        async with fixture.sessions() as db:
            db.add_all(_agent_runtime_rows())
            from backend.services.repository_memory_service import (
                Candidate,
                save_candidate,
            )

            await save_candidate(
                db,
                repository_id=745,
                repository="owner/browser-fixture",
                source_kind="pull_request",
                source_id=500,
                source_number=42,
                source_revision="1" * 40,
                candidate=Candidate(
                    content="The test archive requires the package manifest.",
                    evidence="The build failed because the package manifest was missing.",
                ),
            )
            for source, content, evidence in (
                (
                    606,
                    "Preserve the archive's generated manifest.",
                    "The current fixture requires the generated manifest.",
                ),
                (
                    607,
                    "Reuse the legacy manifest from checkout.",
                    "An older fixture used a manifest checked in with the source.",
                ),
            ):
                await save_candidate(
                    db,
                    repository_id=746,
                    repository="owner/merge-fixture",
                    source_kind="issue",
                    source_id=source,
                    source_number=81,
                    source_revision=None,
                    candidate=Candidate(content=content, evidence=evidence),
                )
            db.add_all(
                [
                    ChatConversation(
                        id=_COMMIT_CHAT,
                        owner_id=1,
                        title="Commit review fixture",
                        repository="owner/browser-fixture",
                        repository_id="745",
                    ),
                    ChatTurn(
                        id=_COMMIT_TURN,
                        conversation_id=_COMMIT_CHAT,
                        request_id=_COMMIT_TURN,
                        request_digest="a" * 64,
                        message="Prepare a documentation commit.",
                        answer="Review the proposed file changes.",
                        status="completed",
                        tool_events=[
                            {"name": "propose_commit", "status": "approval_required"}
                        ],
                    ),
                    ChatAction(
                        id="b6aed6c5-dc3f-4a79-8a9d-12d85e13da5a",
                        turn_id=_COMMIT_TURN,
                        tool_call_id="propose-docs",
                        name="propose_commit",
                        repository="owner/browser-fixture",
                        repository_id="745",
                        arguments={
                            "branch": "feature/docs",
                            "head_sha": "a" * 40,
                            "message": "Update documentation",
                            "files": [
                                {
                                    "path": "docs/notes.md",
                                    "content": "Review the generated manifest.\n",
                                },
                                {"path": "docs/obsolete.txt", "content": None},
                            ],
                        },
                        status="pending",
                    ),
                    RepoScan(
                        id=1,
                        repo_name="browser-fixture",
                        repo_owner="owner",
                        trigger_type="manual",
                        status="completed",
                        progress=100,
                        overall_health_score=0,
                        total_findings=1,
                    ),
                    ScanFinding(
                        id=1,
                        scan_id=1,
                        file_path="example.py",
                        line_start=12,
                        severity="major",
                        category="reliability",
                        title="Fixture finding",
                        description="A browser fixture finding.",
                        suggestion="Review the fixture.",
                    ),
                    ReviewQueue(
                        id=11,
                        pr_id=42,
                        repo_name="owner/browser-fixture",
                        action="opened",
                        status="failed",
                        error_message="Fixture failure",
                    ),
                    ReviewQueue(
                        id=12,
                        pr_id=43,
                        repo_name="owner/browser-fixture",
                        action="opened",
                        status="completed",
                    ),
                ]
            )
            await db.commit()
        redis = FixtureRedis()
        skills = AgentSkillService(Path(fixture.temporary.name) / "skills")
        workspaces = AgentTeamWorkspaceService(
            Path(fixture.temporary.name) / "workspaces"
        )
        chat_runtime = BrowserChatRuntime()
        catalog_host = FakeHostRegistry()
        catalog_host.allow(identity("0.124.0", "a"))
        catalog_host.allow(identity("0.125.0", "b"))
        catalog_host.allow(identity("0.126.0", "c"), routable=False)

        def runtime_inventory(request: Request):
            if request.cookies.get("test-runtime-host") == "fixture":
                return catalog_host
            return None

        application.dependency_overrides[runtime_catalog.runtime_host_registry] = (
            runtime_inventory
        )
        chat_role = SimpleNamespace(
            candidates=[
                SimpleNamespace(
                    account_id="browser-fixture",
                    provider=SimpleNamespace(id="fixture", label="Fixture provider"),
                    effective_protocol=SimpleNamespace(value="openai_chat_completions"),
                    model=SimpleNamespace(
                        model_id=model_id,
                        display_name=label,
                        capabilities=SimpleNamespace(vision=True, effort=True),
                    ),
                )
                for model_id, label in (
                    ("fixture-reasoner", "Fixture Reasoner"),
                    ("fixture-assistant", "Fixture Assistant"),
                )
            ]
        )
        with (
            patch.object(chat, "get_platform_runtime", lambda: chat_runtime),
            patch.object(chat_service, "get_platform_runtime", lambda: chat_runtime),
            patch.object(
                chat, "resolve_role_from_config", AsyncMock(return_value=chat_role)
            ),
            patch.object(
                chat_service,
                "resolve_role_from_config",
                AsyncMock(return_value=chat_role),
            ),
            patch.object(
                chat_service.AIApiClient, "stream_with_retry", browser_chat_completion
            ),
            patch.object(
                chat_tools,
                "open_repository",
                AsyncMock(
                    return_value=SimpleNamespace(
                        id=745, full_name="owner/browser-fixture"
                    )
                ),
            ),
            patch.object(
                chat_tools, "commit_actor_client", AsyncMock(return_value=object())
            ),
            patch.object(
                chat_tools,
                "publish_commit",
                AsyncMock(
                    return_value={
                        "sha": "b" * 40,
                        "url": f"https://github.com/owner/browser-fixture/commit/{'b' * 40}",
                    }
                ),
            ),
            patch.object(AgentSkillService, "list_skills", _real_list_skills),
            patch.object(agent_management, "AgentSkillService", lambda: skills),
            patch.object(
                agent_management, "AgentTeamWorkspaceService", lambda: workspaces
            ),
            patch.object(
                agent_management.team, "AgentTeamWorkspaceService", lambda: workspaces
            ),
            patch.object(
                webauthn_service, "get_async_redis", AsyncMock(return_value=redis)
            ),
            patch.object(
                personal_security, "get_async_redis", AsyncMock(return_value=redis)
            ),
            patch.object(
                mfa_lockout_service, "get_async_redis", AsyncMock(return_value=redis)
            ),
            patch.object(get_settings(), "passkeys_rp_id", "localhost"),
            patch.object(
                get_settings(),
                "passkeys_origin",
                f"http://localhost:{int(os.environ.get('SAKURA_E2E_PORT', '8768'))}",
            ),
            patch.object(get_settings(), "passkeys_enabled", True),
        ):
            yield


app.router.lifespan_context = browser_lifespan
