"""Durable worker liveness and cancellation windows use actual SQL state."""

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.core.time_service import now_utc
from backend.models.database import AppConfig
from backend.services.billing_context import BillingContext, bind_billing_context
from tests.test_service_execution_capacity import RealSQLFactory, bind_test_operation
from tests.test_service_execution_capacity import capacity_db as capacity_db_fixture

capacity_db = capacity_db_fixture

ASYNC_COMPLETION_TIMEOUT = 20


@pytest.mark.asyncio
async def test_repeated_cancellation_during_heartbeat_join_still_releases(
    capacity_db, monkeypatch
):
    module, limiter, engine, _ = capacity_db
    instant = now_utc()
    limiter.clock = lambda: instant
    limiter.heartbeat_seconds = 0.01
    started = asyncio.Event()
    proceed = asyncio.Event()
    body_done = asyncio.Event()
    real_renew = limiter.renew_ownership

    async def delayed_renew(lease):
        started.set()
        await proceed.wait()
        return await real_renew(lease)

    monkeypatch.setattr(limiter, "renew_ownership", delayed_renew)

    async def work():
        with bind_test_operation("agent"):
            async with limiter.own("agent"):
                await body_done.wait()

    task = asyncio.create_task(work())
    await asyncio.wait_for(started.wait(), ASYNC_COMPLETION_TIMEOUT)
    body_done.set()
    await asyncio.sleep(0.01)
    task.cancel()
    await asyncio.sleep(0.01)
    task.cancel()
    proceed.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, ASYNC_COMPLETION_TIMEOUT)
    with Session(engine) as session:
        assert all(
            row.state == "released"
            for row in session.scalars(select(module.ServiceExecutionOwnership))
        )


@pytest.mark.asyncio
async def test_new_work_reads_persisted_timing_without_settings_cache(capacity_db):
    module, _, engine, _ = capacity_db
    defaults = SimpleNamespace(service_execution_lease_seconds=300)
    limiter = module.ServiceExecutionCapacity(
        session_factory=RealSQLFactory(engine),
        settings_provider=lambda: defaults,
    )
    with Session(engine) as session:
        session.add(
            AppConfig(key_name="service_execution_lease_seconds", key_value="90")
        )
        session.commit()
    with bind_test_operation("agent"):
        first = await limiter.acquire_ownership("agent")
        assert first.duration_seconds == 90
        with Session(engine) as session:
            session.scalar(
                select(AppConfig).where(
                    AppConfig.key_name == "service_execution_lease_seconds"
                )
            ).key_value = "60"
            session.commit()
        second = await limiter.acquire_ownership("agent")
        assert second.duration_seconds == 60 and first.duration_seconds == 90
        await limiter.release_ownership(first)
        await limiter.release_ownership(second)


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["nan", "inf", "0", "-1"])
async def test_invalid_saved_timing_fails_closed(capacity_db, value):
    module, _, engine, _ = capacity_db
    with Session(engine) as session:
        session.add(
            AppConfig(key_name="service_execution_lease_seconds", key_value=value)
        )
        session.commit()
    limiter = module.ServiceExecutionCapacity(session_factory=RealSQLFactory(engine))
    with (
        bind_test_operation("agent"),
        pytest.raises(module.ServiceExecutionCapacityError),
    ):
        await limiter.acquire_ownership("agent")


@pytest.mark.asyncio
async def test_cancel_after_sql_commit_keeps_resource_for_release(
    capacity_db, monkeypatch
):
    module, limiter, engine, _ = capacity_db
    instant = now_utc()
    limiter.clock = lambda: instant
    committed = asyncio.Event()
    proceed = asyncio.Event()
    original = limiter.acquire_ownership

    async def delayed_result(feature, *, running):
        resource = await original(feature, running=running)
        committed.set()
        await proceed.wait()
        return resource

    monkeypatch.setattr(limiter, "acquire_ownership", delayed_result)
    context = BillingContext(None, str(uuid4()), "agent", {}, "isolated_commit_test")

    async def work():
        with bind_billing_context(context):
            async with limiter.own("agent"):
                pytest.fail("cancelled acquisition must never dispatch work")

    task = asyncio.create_task(work())
    await asyncio.wait_for(committed.wait(), ASYNC_COMPLETION_TIMEOUT)
    task.cancel()
    await asyncio.sleep(0.01)
    task.cancel()
    proceed.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, ASYNC_COMPLETION_TIMEOUT)
    with Session(engine) as session:
        ownership = session.scalar(
            select(module.ServiceExecutionOwnership).where(
                module.ServiceExecutionOwnership.operation_id == context.operation_id
            )
        )
        assert ownership.state == "released"


@pytest.mark.asyncio
async def test_expired_and_released_owner_never_revives_or_releases_other_token(
    capacity_db,
):

    module, limiter, engine, _ = capacity_db
    instant = now_utc()
    limiter.clock = lambda: instant
    context = BillingContext(None, str(uuid4()), "agent", {}, "isolated_fencing_test")
    with bind_billing_context(context):
        old = await limiter.acquire_ownership("agent")
        instant += timedelta(seconds=3)
        assert not await limiter.renew_ownership(old)
        replacement = await limiter.acquire_ownership("agent")
        assert replacement.token != old.token
        await limiter.release_ownership(old)
        assert await limiter.renew_ownership(replacement, running=True)
        async with RealSQLFactory(engine)() as session:
            assert await module.has_live_service_execution_ownership(
                session, context.operation_id, instant=instant
            )
        await limiter.release_ownership(replacement)
        assert not await limiter.renew_ownership(replacement)
        async with RealSQLFactory(engine)() as session:
            assert not await module.has_live_service_execution_ownership(
                session, context.operation_id, instant=instant
            )
