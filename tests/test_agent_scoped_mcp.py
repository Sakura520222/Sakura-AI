"""Shared deployment policies stay scoped to a live actor and Agent execution."""

from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.orm import Session

from backend.core.ai_protocol.models import UnifiedRequest, UnifiedTool
from backend.models.agent_team_models import AgentTeamTask
from backend.models.database import Base
from backend.models.telegram_models import TelegramUser
from backend.services.activity_observability.observer import _replayable_request
from backend.services.agent_team.mcp_runtime import MCPRuntime
from backend.services.agent_team.plugin_config import (
    PluginConfigError,
    parse_harness_plugins,
)
from backend.services.agent_team.scoped_mcp import (
    AgentMCPConfiguration,
    MCPTaskScope,
    project_scoped_mcp,
)
from backend.services.ai_reviewer.unified_client import _tools_from_legacy
from tests import test_agent_subagents

persistence = test_agent_subagents.persistence


def config():
    return parse_harness_plugins(
        {
            "version": 1,
            "mcp": {
                "servers": [
                    {
                        "id": "docs",
                        "url": "https://example.test/mcp",
                        "tools": {
                            "lookup": {"read_only": True},
                            "mutate": {"read_only": False},
                            "disabled": {"read_only": True, "enabled": False},
                            "write_capability": {
                                "read_only": True,
                                "required_capabilities": ["filesystem.write"],
                            },
                        },
                    },
                    {
                        "id": "global",
                        "url": "https://example.test/other",
                        "default_policy": {"read_only": True},
                    },
                ]
            },
            "mcp_repository_scopes": {"docs": ["O/R"]},
        }
    )


def test_scoped_projection_for_read_only_and_regular_agent():
    binding = MCPTaskScope(1, 2, "alice", "o/r", 42, "operation", 1, 0, "manual_issue")
    assert project_scoped_mcp(config(), None, read_only=False).servers == ()
    readonly = project_scoped_mcp(config(), binding, read_only=True)
    assert [item.id for item in readonly.servers] == ["docs"]
    assert set(readonly.servers[0].tools) == {"lookup"}
    assert not readonly.servers[0].default_policy.enabled
    assert (
        project_scoped_mcp(
            config(), replace(binding, repository="x/y"), read_only=True
        ).servers
        == ()
    )
    regular = project_scoped_mcp(config(), binding, read_only=False)
    assert [item.id for item in regular.servers] == ["docs", "global"]


@pytest.fixture
def scoped_database(persistence, monkeypatch):
    _, engine = persistence
    Base.metadata.create_all(engine, tables=[TelegramUser.__table__])
    with Session(engine) as db:
        task = db.get(AgentTeamTask, 1)
        task.started_by = "Alice"
        task.status = "editing"
        db.add(TelegramUser(id=1, github_username="alice", is_active=True))
        db.commit()
    authorize_repository = AsyncMock(
        return_value=SimpleNamespace(id=42, full_name="o/r")
    )
    monkeypatch.setattr(
        "backend.services.chat_tools.open_repository", authorize_repository
    )
    return engine, authorize_repository


@pytest.mark.asyncio
async def test_cloud_read_only_discovery_revokes_actor_before_transport(
    scoped_database, monkeypatch
):
    engine, authorize_repository = scoped_database
    with Session(engine) as db:
        db.get(AgentTeamTask, 1).source_type = "cloud"
        db.commit()
    cloud_check = AsyncMock()
    monkeypatch.setattr(
        "backend.services.agent_team.cloud_tasks.require_cloud_task_scope", cloud_check
    )
    scoped = AgentMCPConfiguration(1, read_only=False)
    runtime = MCPRuntime(
        load_config=lambda: scoped.project(config()),
        authorize=AsyncMock(return_value=True),
        audit=AsyncMock(),
    )
    transport_opened = []
    definitions = [
        SimpleNamespace(
            name=name,
            description="fixture",
            input_schema={"type": "object"},
            output_schema=None,
        )
        for name in ("lookup", "mutate", "unlisted")
    ]
    fake = SimpleNamespace(
        list_tools=AsyncMock(
            return_value=SimpleNamespace(tools=definitions, next_cursor=None)
        )
    )

    @asynccontextmanager
    async def client(server, _policy=None):
        transport_opened.append(server.id)
        yield fake, set()

    monkeypatch.setattr(runtime, "_client", client)
    admitted = await runtime.discover()
    assert [tool.remote_name for tool in admitted] == ["lookup"]
    dynamic = _tools_from_legacy([admitted[0].get_schema()])[0]
    stable = UnifiedTool("read_file", "Fixture", {"type": "object"})
    wire = UnifiedRequest(
        "fixture", [], 128, tools=[stable, dynamic], tool_choice=dynamic.name
    )
    replay = _replayable_request(wire)
    assert replay.tools == [stable] and replay.tool_choice is None
    assert wire.tools == [stable, dynamic] and wire.tool_choice == dynamic.name
    assert cloud_check.await_count >= 1
    assert authorize_repository.await_args.args == ("o/r", "alice")
    with Session(engine) as db:
        db.get(TelegramUser, 1).is_active = False
        db.commit()
    denied = await runtime.invoke(
        "docs",
        "lookup",
        {},
        expected_digest=admitted[0].digest,
        expected_policy=admitted[0].policy,
    )
    assert not denied.success
    assert transport_opened == ["docs"]
    await runtime.close()


@pytest.mark.asyncio
async def test_scope_cannot_rebind_to_replacement_task_or_repository(scoped_database):
    engine, repo = scoped_database
    original = AgentMCPConfiguration(1, read_only=False)
    assert (await original.project(config())).servers
    repo.return_value = SimpleNamespace(id=43, full_name="o/r")
    with pytest.raises(PluginConfigError, match="mcp_task_scope_changed"):
        await original.project(config())
    repo.return_value = SimpleNamespace(id=42, full_name="o/r")
    with Session(engine) as db:
        db.get(AgentTeamTask, 1).execution_round += 1
        db.commit()
    with pytest.raises(PluginConfigError, match="mcp_task_scope_changed"):
        await original.project(config())
