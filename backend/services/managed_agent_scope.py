"""SQL ownership check for a managed native process in an Agent task."""

from sqlalchemy import select

from backend.core.time_service import now_utc
from backend.models.agent_team_models import AgentTeamTask, AgentTeamTaskStatus
from backend.models.service_execution_models import ServiceExecutionOwnership
from backend.services.agent_team.execution import execution_workspace_key
from backend.services.service_execution_capacity import ExecutionOwnership


async def managed_agent_task_is_live(
    runner,
    owner: ExecutionOwnership,
    *,
    task_id: int,
    execution_round: int,
    user_id: int,
    session_factory,
) -> bool:
    if session_factory is None:
        return False
    async with session_factory() as db:
        workspace = await db.scalar(
            select(AgentTeamTask.workspace_path)
            .join(
                ServiceExecutionOwnership,
                ServiceExecutionOwnership.operation_id
                == AgentTeamTask.billing_operation_id,
            )
            .where(
                AgentTeamTask.id == task_id,
                AgentTeamTask.execution_round == execution_round,
                AgentTeamTask.status.in_(
                    (
                        AgentTeamTaskStatus.EDITING.value,
                        AgentTeamTaskStatus.ITERATING.value,
                    )
                ),
                ServiceExecutionOwnership.token == owner.token,
                ServiceExecutionOwnership.operation_id == owner.operation_id,
                ServiceExecutionOwnership.owner_id == owner.owner_id,
                ServiceExecutionOwnership.feature == "agent",
                ServiceExecutionOwnership.user_id == user_id,
                ServiceExecutionOwnership.state == "running",
                ServiceExecutionOwnership.expires_at > now_utc(),
            )
        )
    if not workspace:
        return False
    try:
        return (
            execution_workspace_key(workspace, runner.workspace_service)
            == runner.workspace_key
        )
    except ValueError:
        return False
