"""Acquire Activity write locks from the session down to its child rows."""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.models.activity_observability_models import (
    ActivityInvocation,
    ActivityInvocationWorkUnit,
    ActivityObservabilitySession,
)


async def lock_activity_session(
    db: AsyncSession, session_id: int
) -> ActivityObservabilitySession:
    # An event locks the session to allocate its sequence, then inserts foreign
    # keys to invocation/work unit rows. Lock the session before those children
    # even in writers that append the event only at the end of the transaction.
    session = await db.get(
        ActivityObservabilitySession,
        session_id,
        with_for_update=True,
        populate_existing=True,
    )
    if session is None:
        raise ValueError(f"ActivityObservabilitySession not found: {session_id}")
    return session


async def lock_activity_invocation(
    db: AsyncSession, invocation_id: int
) -> ActivityInvocation:
    session_id = (
        await db.execute(
            select(ActivityInvocation.session_id).where(
                ActivityInvocation.id == invocation_id
            )
        )
    ).scalar_one_or_none()
    if session_id is None:
        raise ValueError(f"ActivityInvocation not found: {invocation_id}")
    await lock_activity_session(db, session_id)
    invocation = await db.get(
        ActivityInvocation, invocation_id, with_for_update=True, populate_existing=True
    )
    if invocation is None:
        raise ValueError(f"ActivityInvocation not found: {invocation_id}")
    return invocation


async def lock_activity_work_unit(
    db: AsyncSession, work_unit_id: int
) -> tuple[ActivityInvocation, ActivityInvocationWorkUnit]:
    invocation_id = (
        await db.execute(
            select(ActivityInvocationWorkUnit.invocation_id).where(
                ActivityInvocationWorkUnit.id == work_unit_id
            )
        )
    ).scalar_one_or_none()
    if invocation_id is None:
        raise ValueError(f"ActivityInvocationWorkUnit not found: {work_unit_id}")
    invocation = await lock_activity_invocation(db, invocation_id)
    work_unit = await db.get(
        ActivityInvocationWorkUnit,
        work_unit_id,
        with_for_update=True,
        populate_existing=True,
    )
    if work_unit is None:
        raise ValueError(f"ActivityInvocationWorkUnit not found: {work_unit_id}")
    if work_unit.session_id != invocation.session_id:
        raise ValueError("work unit does not belong to invocation session")
    return invocation, work_unit
