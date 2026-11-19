"""Fresh actor, task and repository projection of installed MCP configuration."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import func, select

from backend.models import database
from backend.models.agent_team_models import AgentTeamSourceType, AgentTeamTask
from backend.models.telegram_models import TelegramUser
from backend.services.agent_team.capability_policy import READ_ONLY_CAPABILITIES
from backend.services.agent_team.mcp_runtime import (
    MCPConfig,
    MCPServerConfig,
    MCPToolPolicy,
)
from backend.services.agent_team.plugin_config import (
    HarnessPluginConfig,
    PluginConfigError,
)
from backend.services.billing_context import get_billing_context

_ACTIVE = frozenset(
    {
        "queued",
        "cloning",
        "planning",
        "editing",
        "self_reviewing",
        "validating",
        "pushing",
        "pr_opened",
        "external_reviewing",
        "iterating",
    }
)


@dataclass(frozen=True)
class MCPTaskScope:
    task_id: int
    actor_id: int
    username: str
    repository: str
    repository_id: int
    operation_id: str
    execution_round: int
    resume_count: int
    source_type: str


def project_read_only_server(
    server: MCPServerConfig, *, tool_names: frozenset[str] | None = None
) -> MCPServerConfig | None:
    tools = {
        name: policy
        for name, policy in server.tools.items()
        if (tool_names is None or name in tool_names)
        and policy.enabled
        and policy.read_only
        and set(policy.required_capabilities) <= READ_ONLY_CAPABILITIES
    }
    if not server.enabled or not tools:
        return None
    return server.model_copy(
        update={"default_policy": MCPToolPolicy(enabled=False), "tools": tools}
    )


def project_scoped_mcp(
    config: HarnessPluginConfig, scope: MCPTaskScope | None, *, read_only: bool
) -> MCPConfig:
    """Project only the repository scope proven by an owning task."""
    if scope is None:
        return MCPConfig()
    servers = []
    for server in config.mcp.servers:
        if not server.enabled:
            continue
        repositories = config.mcp_repository_scopes.get(server.id)
        if repositories is not None and scope.repository.casefold() not in {
            name.casefold() for name in repositories
        }:
            continue
        if read_only:
            # Delegated read-only consumers need an explicit repo and exact
            # tool attestation. Discovery alone grants no executable effects.
            if repositories is None:
                continue
            projected = project_read_only_server(server)
            if projected is None:
                continue
            server = projected
        servers.append(server)
    return MCPConfig(servers=tuple(servers))


async def load_mcp_task_scope(task_id: int) -> MCPTaskScope:
    """Require the current task, its registered actor and the installed repository."""
    from backend.services.chat_tools import open_repository

    try:
        async with database.async_session() as db:
            task = await db.get(AgentTeamTask, task_id)
            if (
                task is None
                or task.status not in _ACTIVE
                or not task.started_by
                or not task.billing_operation_id
            ):
                raise PluginConfigError("mcp_task_scope_unavailable")
            active = get_billing_context()
            if active is not None and (
                active.feature != "agent"
                or active.operation_id != task.billing_operation_id
                or active.source.get("agent_task_id", task_id) != task_id
            ):
                raise PluginConfigError("mcp_task_scope_unavailable")
            actor = (
                await db.execute(
                    select(TelegramUser).where(
                        func.lower(TelegramUser.github_username)
                        == task.started_by.casefold(),
                        TelegramUser.is_active.is_(True),
                    )
                )
            ).scalar_one_or_none()
            if actor is None:
                raise PluginConfigError("mcp_task_scope_unavailable")
            actor_id = actor.id
            username = actor.github_username

        if task.source_type == AgentTeamSourceType.CLOUD.value:
            from backend.services.agent_team.cloud_tasks import require_cloud_task_scope

            await require_cloud_task_scope(task)
        repo = await open_repository(task.repo_full_name, username)
        if (
            type(repo.id) is not int
            or repo.id <= 0
            or repo.full_name.casefold() != task.repo_full_name.casefold()
        ):
            raise PluginConfigError("mcp_task_scope_unavailable")
        return MCPTaskScope(
            task_id,
            actor_id,
            username.casefold(),
            task.repo_full_name.casefold(),
            repo.id,
            task.billing_operation_id,
            task.execution_round,
            task.resume_count,
            task.source_type,
        )
    except PluginConfigError:
        raise
    except Exception:
        raise PluginConfigError("mcp_task_scope_unavailable") from None


class AgentMCPConfiguration:
    """Bind MCP to the first verified execution and never rebind a suspended lane."""

    def __init__(self, task_id: int | None, *, read_only: bool) -> None:
        self._task_id = task_id
        self._read_only = read_only
        self._scope: MCPTaskScope | None = None

    async def project(self, config: HarnessPluginConfig) -> MCPConfig:
        if self._task_id is None or not any(
            server.enabled for server in config.mcp.servers
        ):
            return MCPConfig()
        current = await load_mcp_task_scope(self._task_id)
        if self._scope is None:
            self._scope = current
        if current != self._scope:
            raise PluginConfigError("mcp_task_scope_changed")
        return project_scoped_mcp(
            config,
            current,
            read_only=self._read_only
            or current.source_type == AgentTeamSourceType.CLOUD.value,
        )
