"""Bind shared GitHub reads to the durable Cloud Task actor and attempt."""

from typing import Any

from loguru import logger
from pydantic import ValidationError

from backend.models import database
from backend.models.agent_team_models import AgentTeamSourceType, AgentTeamTask
from backend.services.agent_team.billing_admission import (
    current_cloud_delivery_generation,
)
from backend.services.agent_team.tools.base import (
    BaseTool,
    ToolContext,
    ToolMetadata,
    ToolResult,
)
from backend.services.billing_context import get_billing_context
from backend.services.chat_tools import open_repository
from backend.services.github_read_tools import (
    GITHUB_READ_TOOLS,
    parse_tool_arguments,
    read_github_tool,
    tool_definition,
)


class GitHubReadTool(BaseTool):
    """Expose an existing repository metadata operation without workspace or credentials access."""

    def __init__(self, name: str):
        self.name = name
        description, self._arguments = GITHUB_READ_TOOLS[name]
        self._schema = tool_definition(name, description, self._arguments)

    def is_read_only(self) -> bool:
        return True

    def runtime_metadata(self) -> ToolMetadata:
        return ToolMetadata(read_only=True, parallel_safe=True, workspace_access=False)

    def validate_input(self, args: dict[str, Any], ctx: ToolContext) -> str | None:
        if ctx.extra.get("cloud_github_read") is not True:
            return "GitHub metadata requires an authorized Cloud Task."
        try:
            parse_tool_arguments(self._arguments, args)
        except ValidationError, ValueError:
            return "Invalid GitHub metadata arguments."
        return None

    async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        from backend.services.agent_team.cloud_tasks import require_cloud_task_scope

        billing = get_billing_context()
        generation = current_cloud_delivery_generation()
        task_id = billing.source.get("agent_task_id") if billing else None
        repository = billing.source.get("repo_full_name") if billing else None
        if (
            ctx.extra.get("cloud_github_read") is not True
            or billing is None
            or billing.feature != "agent"
            or type(task_id) is not int
            or task_id <= 0
            or not isinstance(repository, str)
            or generation is None
        ):
            return ToolResult(
                False,
                error="Cloud Task scope is required.",
                error_code="GITHUB_SCOPE_REQUIRED",
            )
        try:
            parsed = parse_tool_arguments(self._arguments, args)
            async with database.async_session() as db:
                task = await db.get(AgentTeamTask, task_id)
            if (
                task is None
                or task.source_type != AgentTeamSourceType.CLOUD.value
                or task.billing_operation_id != billing.operation_id
                or task.resume_count != generation
                or task.repo_full_name.casefold() != repository.casefold()
            ):
                return ToolResult(
                    False,
                    error="Cloud Task scope changed.",
                    error_code="GITHUB_SCOPE_CHANGED",
                )

            async def authorize_repository():
                await require_cloud_task_scope(task)
                return await open_repository(task.repo_full_name, task.started_by or "")

            repo = await authorize_repository()
            return ToolResult(
                True,
                output=await read_github_tool(
                    repo, self.name, parsed, reauthorize=authorize_repository
                ),
            )
        except Exception:
            logger.opt(exception=True).debug(
                "GitHub metadata read unavailable in Cloud Task: task_id={}, tool={}",
                task_id,
                self.name,
            )
            return ToolResult(
                False,
                error="GitHub metadata was unavailable or outside the authorized scope.",
                error_code="GITHUB_READ_UNAVAILABLE",
            )
