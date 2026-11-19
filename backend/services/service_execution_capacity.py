"""Database-backed worker liveness, independent of per-user billing admission."""

from __future__ import annotations

import asyncio
import math
import os
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import timedelta
from uuid import uuid4

from loguru import logger
from sqlalchemy import select, update
from sqlalchemy.exc import DBAPIError

from backend.core.config import get_settings
from backend.core.time_service import now_utc
from backend.models import database
from backend.models.database import AppConfig
from backend.models.service_execution_models import ServiceExecutionOwnership
from backend.services.billing_context import get_billing_context

EXECUTION_FEATURES = frozenset(
    {"pr_review", "issue_analysis", "agent", "repo_scan", "chat", "memory_reflection"}
)
TRANSACTION_RETRY_SECONDS = 0.25


class ServiceExecutionCapacityError(RuntimeError):
    """Worker liveness coordination is unavailable."""


class ServiceExecutionLeaseLost(ServiceExecutionCapacityError):
    """Execution must stop because the worker lost its lease."""


@dataclass(frozen=True, slots=True)
class ExecutionOwnership:
    token: str
    operation_id: str
    feature: str
    owner_id: str
    duration_seconds: float


@dataclass(slots=True)
class _TaskHold:
    task: asyncio.Task
    feature: str
    operation_id: str | None
    ownership: ExecutionOwnership | None = None
    failure: BaseException | None = None


_task_holds: ContextVar[tuple[_TaskHold, ...]] = ContextVar(
    "sakura_service_execution_holds", default=()
)


def current_service_execution_ownership(feature: str) -> ExecutionOwnership | None:
    """Return the active worker lease for an ownership check in a child callback."""
    context = get_billing_context()
    if context is None:
        return None
    return next(
        (
            hold.ownership
            for hold in reversed(_task_holds.get())
            if hold.feature == feature
            and hold.operation_id == context.operation_id
            and hold.failure is None
            and hold.ownership is not None
        ),
        None,
    )


def current_service_execution_failure() -> BaseException | None:
    """Let the worker distinguish coordination loss before catching cancel.

    The heartbeat writes the shared hold before cancelling its owner. Child
    tasks inherit the context but must not observe another task's failure as
    their own cancellation reason.
    """
    task = asyncio.current_task()
    return next(
        (
            hold.failure
            for hold in reversed(_task_holds.get())
            if hold.task is task and hold.failure is not None
        ),
        None,
    )


async def has_live_service_execution_ownership(
    session, operation_id, *, instant=None, for_update=False
):
    """Read worker liveness without locking financial rows."""
    statement = (
        select(ServiceExecutionOwnership.token)
        .where(
            ServiceExecutionOwnership.operation_id == operation_id,
            ServiceExecutionOwnership.state.in_(("queued", "running")),
            ServiceExecutionOwnership.expires_at > (instant or now_utc()),
        )
        .limit(1)
    )
    if for_update:
        # A recovery batch may have established an older REPEATABLE READ
        # snapshot. A locking/current read must observe the latest heartbeat.
        statement = statement.with_for_update()
    result = await session.execute(statement)
    return result.scalar_one_or_none() is not None


async def _join_without_cancelling(task):
    """Observe a child result after any number of owner cancellation requests.

    Return whether the owner was interrupted so acquisition can retain its
    committed result for cleanup before propagating cancellation. Awaiting the
    child directly in an except block would let a second cancel interrupt it.
    """
    interrupted = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            interrupted = True
        except BaseException:
            # task.result() below observes and propagates the child exception.
            break
    return task.result(), interrupted


def _retryable_database_conflict(exc: DBAPIError) -> bool:
    original = exc.orig
    code = getattr(original, "sqlstate", None) or getattr(original, "pgcode", None)
    if code in {"40001", "40P01"}:
        return True
    args = getattr(original, "args", ())
    if args and args[0] in {1205, 1213}:  # MySQL lock timeout / deadlock.
        return True
    return "database is locked" in str(original).lower()


class ServiceExecutionCapacity:
    """Coordinate each worker's lease through short-lived SQL sessions."""

    def __init__(
        self,
        *,
        session_factory=None,
        settings_provider=get_settings,
        lease_seconds: float | None = None,
        heartbeat_seconds: float | None = None,
        clock=now_utc,
    ):
        self.session_factory = session_factory
        self.settings_provider = settings_provider
        self.lease_seconds = lease_seconds
        self.heartbeat_seconds = heartbeat_seconds
        self.clock = clock
        self.owner_id = f"pid:{os.getpid()}:{uuid4().hex}"

    def _validate_lease_duration(self, value) -> float:
        try:
            if isinstance(value, bool):
                raise ValueError("Boolean timing")
            lease = float(value)
            heartbeat = self._heartbeat_period(lease)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ServiceExecutionCapacityError(
                "Invalid execution lease timing"
            ) from exc
        if (
            not all(math.isfinite(value) and value > 0 for value in (lease, heartbeat))
            or heartbeat >= lease
        ):
            raise ServiceExecutionCapacityError("Invalid execution lease timing")
        return lease

    def _heartbeat_period(self, duration):
        if isinstance(self.heartbeat_seconds, bool):
            raise ValueError("Boolean heartbeat")
        return float(
            self.heartbeat_seconds
            if self.heartbeat_seconds is not None
            else duration / 3
        )

    async def _lease_duration(self, session) -> float:
        if self.lease_seconds is not None:
            return self._validate_lease_duration(self.lease_seconds)
        value = await session.scalar(
            select(AppConfig.key_value).where(
                AppConfig.key_name == "service_execution_lease_seconds"
            )
        )
        if value is None:
            value = self.settings_provider().service_execution_lease_seconds
        return self._validate_lease_duration(value)

    def _factory(self):
        factory = self.session_factory or database.async_session
        if factory is None:
            raise ServiceExecutionCapacityError("Execution lease database unavailable")
        return factory

    async def _transaction(self, feature, action):
        if feature not in EXECUTION_FEATURES:
            raise ValueError("Unsupported service execution feature")
        factory = self._factory()
        # Retry only transaction conflicts, never an unavailable database or an
        # arbitrary constraint failure. Three attempts bound lock contention.
        for attempt in range(3):
            try:
                async with factory() as session:
                    async with session.begin():
                        return await action(session)
            except DBAPIError as exc:
                if not _retryable_database_conflict(exc) or attempt == 2:
                    raise ServiceExecutionCapacityError(
                        "Execution lease database transaction failed"
                    ) from exc
            await asyncio.sleep(TRANSACTION_RETRY_SECONDS)
        raise AssertionError("Unreachable execution lease transaction")

    async def acquire_ownership(
        self, feature: str, *, running: bool = False
    ) -> ExecutionOwnership | None:
        context = get_billing_context()
        if context is None:
            return None

        async def acquire(session):
            duration = await self._lease_duration(session)
            instant = self.clock()
            ownership = ExecutionOwnership(
                uuid4().hex, context.operation_id, feature, self.owner_id, duration
            )
            session.add(
                ServiceExecutionOwnership(
                    token=ownership.token,
                    operation_id=ownership.operation_id,
                    feature=feature,
                    owner_id=self.owner_id,
                    user_id=context.user_id,
                    state="running" if running else "queued",
                    acquired_at=instant,
                    renewed_at=instant,
                    expires_at=instant + timedelta(seconds=duration),
                )
            )
            await session.flush()
            return ownership

        return await self._transaction(feature, acquire)

    async def renew_ownership(
        self, ownership: ExecutionOwnership, *, running=False
    ) -> bool:
        async def renewal(session):
            row = await session.get(
                ServiceExecutionOwnership, ownership.token, with_for_update=True
            )
            instant = self.clock()
            if (
                row is None
                or row.operation_id != ownership.operation_id
                or row.feature != ownership.feature
                or row.owner_id != ownership.owner_id
                or row.state not in ("queued", "running")
                or row.expires_at <= instant
            ):
                return False
            row.renewed_at = instant
            row.expires_at = instant + timedelta(seconds=ownership.duration_seconds)
            if running:
                row.state = "running"
            return True

        return await self._transaction(ownership.feature, renewal)

    async def release_ownership(self, ownership: ExecutionOwnership) -> None:
        async def removal(session):
            instant = self.clock()
            await session.execute(
                update(ServiceExecutionOwnership)
                .where(
                    ServiceExecutionOwnership.token == ownership.token,
                    ServiceExecutionOwnership.operation_id == ownership.operation_id,
                    ServiceExecutionOwnership.feature == ownership.feature,
                    ServiceExecutionOwnership.owner_id == ownership.owner_id,
                    ServiceExecutionOwnership.state.in_(("queued", "running")),
                )
                .values(state="released", renewed_at=instant, expires_at=instant)
            )

        await self._transaction(ownership.feature, removal)

    @asynccontextmanager
    async def own(self, feature: str, cancel_event=None, *, admit_billing: bool = True):
        owner = asyncio.current_task()
        if owner is None:
            raise ServiceExecutionCapacityError("Execution lease needs an asyncio task")
        if cancel_event is not None and cancel_event.is_set():
            raise asyncio.CancelledError
        context = get_billing_context()
        operation_id = context.operation_id if context is not None else None
        hold = next(
            (
                hold
                for hold in _task_holds.get()
                if hold.task is owner
                and hold.feature == feature
                and hold.operation_id == operation_id
            ),
            None,
        )
        if hold is not None:
            if hold.failure is not None:
                raise ServiceExecutionLeaseLost(
                    "Execution stopped because its worker lease was lost"
                ) from hold.failure
            yield hold.ownership
            return

        # Per-user admission is independent of worker liveness.
        if admit_billing:
            from backend.services.ai_usage_service import admit_billing_operation

            await admit_billing_operation(session_factory=self.session_factory)
        ownership = None
        heartbeat_stop = asyncio.Event()
        heartbeat = None
        hold_state = _TaskHold(owner, feature, operation_id)

        async def keep_alive(resource):
            duration = resource.duration_seconds
            heartbeat_period = self._heartbeat_period(duration)
            try:
                while not heartbeat_stop.is_set():
                    try:
                        await asyncio.wait_for(
                            heartbeat_stop.wait(), timeout=heartbeat_period
                        )
                    except TimeoutError:
                        pass
                    else:
                        return
                    async with asyncio.timeout(duration / 3):
                        renewed = await self.renew_ownership(resource)
                    if not renewed:
                        raise ServiceExecutionLeaseLost("Worker lease expired")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if hold_state.failure is None:
                    hold_state.failure = exc
                logger.bind(
                    service_feature=feature, service_resource_id=resource.token
                ).opt(exception=True).error("Service execution ownership lost")
                if not heartbeat_stop.is_set():
                    owner.cancel()

        token = _task_holds.set((*_task_holds.get(), hold_state))
        try:
            # Acquisition runs in an observed child task so cancellation during
            # commit cannot discard a newly persisted resource's fenced token.
            ownership, interrupted = await _join_without_cancelling(
                asyncio.create_task(self.acquire_ownership(feature, running=True))
            )
            hold_state.ownership = ownership
            if interrupted:
                raise asyncio.CancelledError
            if ownership is not None:
                heartbeat = asyncio.create_task(keep_alive(ownership))
            if cancel_event is not None and cancel_event.is_set():
                raise asyncio.CancelledError
            yield ownership
        except asyncio.CancelledError:
            if hold_state.failure is not None:
                raise ServiceExecutionLeaseLost(
                    "Execution stopped because its worker lease was lost"
                ) from hold_state.failure
            raise
        finally:
            # Stop the interval wait immediately, but let an in-flight renewal
            # finish its bounded short transaction. Cancelling async database
            # I/O during normal completion can invalidate the connection and
            # leak an unobserved rollback/close failure.
            heartbeat_stop.set()

            async def cleanup_resources():
                try:
                    if heartbeat is not None:
                        await heartbeat
                finally:
                    if ownership is not None:
                        try:
                            # Protect the short handoff to outer worker bill
                            # finalization without holding the ownership row.
                            from backend.services.ai_usage_service import (
                                refresh_billing_admission_liveness,
                            )

                            await refresh_billing_admission_liveness(
                                session_factory=self.session_factory
                            )
                        finally:
                            await self.release_ownership(ownership)

            # One independent cleanup task owns joining AND releasing, and is
            # never awaited without shield. Repeated cancels cannot skip release
            # or abandon a renewal/rollback exception. Process crashes retain
            # finite expiry as the recovery boundary.
            cleanup = asyncio.create_task(cleanup_resources())
            try:
                _, interrupted = await _join_without_cancelling(cleanup)
            finally:
                _task_holds.reset(token)
            if interrupted:
                if hold_state.failure is not None:
                    raise ServiceExecutionLeaseLost(
                        "Execution stopped because its worker lease was lost"
                    ) from hold_state.failure
                raise asyncio.CancelledError
        if hold_state.failure is not None:
            raise ServiceExecutionLeaseLost(
                "Execution stopped because its worker lease was lost"
            ) from hold_state.failure


@asynccontextmanager
async def service_execution_scope(
    feature: str, cancel_event=None, *, admit_billing: bool = True
):
    async with ServiceExecutionCapacity().own(
        feature, cancel_event=cancel_event, admit_billing=admit_billing
    ) as ownership:
        yield ownership
