"""Explicit, repository-bound, read-only MCP access for one live Chat turn."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from loguru import logger
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from backend.core.time_service import now_utc
from backend.models import database
from backend.models.chat_models import ChatConversation, ChatTurn
from backend.models.telegram_models import TelegramUser
from backend.services import chat_tools
from backend.services.agent_team.capability_policy import (
    READ_ONLY_CAPABILITIES,
    Capability,
    CapabilitySession,
    load_runtime_policy,
)
from backend.services.agent_team.mcp_runtime import (
    MCPBoundaryError,
    MCPConfig,
    MCPRuntime,
    schema_validator,
)
from backend.services.agent_team.plugin_config import (
    HarnessPluginConfig,
    PluginConfigError,
    load_registered_plugins,
    resolve_mcp_credential,
)
from backend.services.agent_team.scoped_mcp import project_read_only_server
from backend.services.billing_context import get_billing_context

if TYPE_CHECKING:
    from backend.services.agent_team.tools.mcp_tool import MCPTool
    from backend.services.chat_service import TurnAdmission


def project_chat_mcp(
    config: HarnessPluginConfig,
    *,
    user_id: int,
    repository: str,
    repository_id: str,
) -> MCPConfig:
    grants = {
        grant.server_id: frozenset(grant.tool_names)
        for grant in config.mcp_chat_grants
        if grant.user_id == user_id and grant.repository_id == repository_id
    }
    projected = []
    for server in config.mcp.servers:
        names = grants.get(server.id)
        if names is None:
            continue
        names_scope = config.mcp_repository_scopes.get(server.id)
        if names_scope is not None and repository.casefold() not in {
            name.casefold() for name in names_scope
        }:
            continue
        eligible = project_read_only_server(server, tool_names=names)
        if eligible is not None:
            projected.append(eligible)
    return MCPConfig(servers=tuple(projected))


async def chat_mcp_reads_granted(
    *, user_id: int, repository: str | None, repository_id: str | None
) -> bool:
    """Show registry eligibility without discovering tools or resolving credentials."""
    if not repository or not repository_id:
        return False
    try:
        config = await load_registered_plugins()
    except (PluginConfigError, SQLAlchemyError) as exc:
        logger.warning(
            "Chat MCP registry eligibility unavailable ({})", type(exc).__name__
        )
        return False
    return bool(
        project_chat_mcp(
            config, user_id=user_id, repository=repository, repository_id=repository_id
        ).servers
    )


class ChatMCP:
    """The transient tool inventory belongs to one admitted, consenting turn."""

    def __init__(self, admission: TurnAdmission) -> None:
        self._admission = admission
        self._tools: dict[str, MCPTool] = {}
        self._capabilities = CapabilitySession(
            load_runtime_policy,
            ceiling=READ_ONLY_CAPABILITIES,
            audit=self._audit,
        )
        self._runtime = MCPRuntime(
            load_config=self._load_scoped_config,
            authorize=self._authorize_capabilities,
            audit=self._audit,
            resolve_credential=resolve_mcp_credential,
            read_only=True,
        )

    async def _audit(self, event: dict) -> None:
        admission = self._admission
        logger.bind(
            user_id=admission.user_id,
            conversation_id=admission.conversation_id,
            turn_id=admission.id,
        ).info("Chat MCP policy: {}", event)

    async def _authorize_capabilities(
        self, required: tuple[str, ...], read_only: bool
    ) -> bool:
        return (
            await self._capabilities.check("mcp", required, read_only=read_only)
        ).allowed

    async def _load_scoped_config(self) -> MCPConfig:
        admission = self._admission
        if (
            not admission.mcp_reads_enabled
            or not admission.repository
            or not admission.repository_id
        ):
            return MCPConfig()
        config = project_chat_mcp(
            await load_registered_plugins(),
            user_id=admission.user_id,
            repository=admission.repository,
            repository_id=admission.repository_id,
        )
        if not config.servers:
            return config
        billing = get_billing_context()
        if (
            billing is None
            or billing.feature != "chat"
            or billing.user_id != admission.user_id
            or billing.operation_id != admission.id
            or billing.source.get("chat_conversation_id") != admission.conversation_id
            or billing.source.get("chat_turn_id") != admission.id
        ):
            raise MCPBoundaryError("policy_denied")
        async with database.async_session() as db:
            owner = await db.get(TelegramUser, admission.user_id)
            if (
                owner is None
                or not owner.is_active
                or not owner.github_username
                or owner.github_username.casefold() != admission.username.casefold()
            ):
                raise MCPBoundaryError("policy_denied")
            active = await db.scalar(
                select(ChatConversation.id)
                .join(ChatTurn, ChatTurn.conversation_id == ChatConversation.id)
                .where(
                    ChatConversation.id == admission.conversation_id,
                    ChatConversation.owner_id == admission.user_id,
                    ChatConversation.repository == admission.repository,
                    ChatConversation.repository_id == admission.repository_id,
                    ChatConversation.mcp_reads_enabled.is_(True),
                    ChatConversation.archived_at.is_(None),
                    ChatConversation.deleted_at.is_(None),
                    ChatConversation.active_turn_id == admission.id,
                    ChatConversation.active_until > now_utc(),
                    ChatTurn.id == admission.id,
                    ChatTurn.status == "running",
                )
            )
        if active is None:
            raise MCPBoundaryError("policy_denied")
        repo = await chat_tools.open_repository(
            admission.repository, admission.username
        )
        if str(repo.id) != admission.repository_id:
            raise MCPBoundaryError("policy_denied")
        return config

    def _repository_arguments(self) -> dict[str, str]:
        return {"repository_id": self._admission.repository_id or ""}

    async def definitions(self) -> list[dict]:
        self._tools.clear()
        projected = []
        arguments = self._repository_arguments()
        for tool in await self._runtime.discover():
            definition = tool.get_schema()
            schema = definition["function"]["parameters"]
            try:
                scoped = (
                    schema.get("type") == "object"
                    and set(schema.get("properties", ())) == {"repository_id"}
                    and schema.get("required") == ["repository_id"]
                    and schema_validator(schema).is_valid(arguments)
                )
            except MCPBoundaryError, ValueError, TypeError:
                scoped = False
            if not scoped:
                continue
            definition["function"]["parameters"] = {
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            }
            self._tools[tool.name] = tool
            projected.append(definition)
        return projected

    def has_tool(self, name: str) -> bool:
        return name in self._tools

    async def call(self, name: str, raw_arguments: str) -> dict:
        try:
            tool = self._tools[name]
            if json.loads(raw_arguments or "{}") != {}:
                raise ValueError("unexpected_chat_mcp_arguments")
            result = await self._runtime.invoke(
                tool.server_id,
                tool.remote_name,
                self._repository_arguments(),
                expected_digest=tool.digest,
                expected_policy=tool.policy,
            )
            if result.success:
                # A revocation during an in-flight read fences its result too.
                current = await self._load_scoped_config()
                server = next(
                    (item for item in current.servers if item.id == tool.server_id),
                    None,
                )
                capabilities = (
                    Capability.MCP_INVOKE,
                    Capability.NETWORK_WEB,
                    *tool.policy.required_capabilities,
                )
                if (
                    server is not None
                    and server.tool_policy(tool.remote_name) == tool.policy
                    and await self._authorize_capabilities(capabilities, read_only=True)
                ):
                    return result.output
        except Exception:
            pass
        return {"error": "mcp_read_unavailable_or_denied"}

    async def close(self) -> None:
        self._tools.clear()
        try:
            await self._runtime.close()
        finally:
            await self._capabilities.close()
