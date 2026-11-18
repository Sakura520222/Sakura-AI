"""Real SQL and process evidence for independent worker ownership."""

import asyncio
import importlib
import multiprocessing
from contextlib import asynccontextmanager
from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from backend.core import time_service
from backend.core.time_service import now_utc
from backend.models.database import AppConfig, Base
from backend.services.billing_context import BillingContext, bind_billing_context
from tests.test_billing_wallet import SQLSession

ASYNC_COMPLETION_TIMEOUT = 20


def core():
    assert importlib.util.find_spec("backend.services.service_execution_capacity"), (
        "Workers need database-backed execution ownership"
    )
    return importlib.import_module("backend.services.service_execution_capacity")


def bind_test_operation(feature):
    return bind_billing_context(
        BillingContext(None, str(uuid4()), feature, {}, "lease_regression_test")
    )


class RealSQLSession(SQLSession):
    def __init__(self, session):
        self.session = session

    async def execute(self, *args, **kwargs):
        return self.session.execute(*args, **kwargs)

    def add(self, value):
        self.session.add(value)

    async def flush(self):
        self.session.flush()

    async def commit(self):
        self.session.commit()

    async def rollback(self):
        self.session.rollback()

    @asynccontextmanager
    async def begin(self):
        with self.session.begin():
            yield


class RealSQLFactory:
    def __init__(self, engine):
        self.engine = engine

    @asynccontextmanager
    async def __call__(self):
        with Session(self.engine, expire_on_commit=False) as session:
            yield RealSQLSession(session)


@pytest.fixture
def capacity_db(tmp_path):
    module = core()
    path = tmp_path / "capacity.sqlite"
    engine = create_engine(
        f"sqlite:///{path}", connect_args={"autocommit": False, "timeout": 0.2}
    )
    try:
        Base.metadata.create_all(engine)
        factory = RealSQLFactory(engine)
        system_time = time_service.get_time_service()
        instant = system_time.now_utc()
        limiter = module.ServiceExecutionCapacity(
            session_factory=factory,
            lease_seconds=2,
            clock=lambda: instant,
        )

        class CapacityClock:
            def now_utc(self):
                return limiter.clock()

            def monotonic(self):
                return system_time.monotonic()

        # Every consumer, including billing admission and ORM timestamp
        # defaults, observes the same logical instant. Expiry/renewal tests
        # advance limiter.clock explicitly; actual watchdogs keep real time.
        scoped_time = time_service.TimeService(
            system_time.resolved_timezone, CapacityClock()
        )
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(time_service, "_time_service", scoped_time)
            yield module, limiter, engine, path
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_nested_ownership_is_reentrant_only_in_the_same_task(capacity_db):
    _, limiter, _, _ = capacity_db

    async def child():
        async with limiter.own("issue_analysis") as lease:
            return lease.token

    with bind_test_operation("issue_analysis"):
        async with limiter.own("issue_analysis") as outer:
            async with limiter.own("issue_analysis") as nested:
                assert nested is outer
                assert (
                    await asyncio.wait_for(
                        asyncio.create_task(child()), ASYNC_COMPLETION_TIMEOUT
                    )
                    != outer.token
                )


@pytest.mark.asyncio
async def test_heartbeat_keeps_running_task_and_loss_stops_owner(
    capacity_db, monkeypatch
):
    module, limiter, engine, _ = capacity_db
    instant = now_utc()
    limiter.clock = lambda: instant
    limiter.lease_seconds = 2
    limiter.heartbeat_seconds = 0.025
    renewed_twice = asyncio.Event()
    renewals = 0
    real_renew = limiter.renew_ownership

    async def advance_and_renew(lease):
        nonlocal instant, renewals
        # Advance the domain clock by less than one TTL per actual SQL renewal.
        # This proves extension past the initial expiry without a CPU/IO race.
        instant += timedelta(seconds=1)
        renewed = await real_renew(lease)
        if renewed:
            renewals += 1
            if renewals >= 2:
                renewed_twice.set()
        return renewed

    monkeypatch.setattr(limiter, "renew_ownership", advance_and_renew)
    with bind_test_operation("pr_review"):
        async with limiter.own("pr_review") as lease:
            initial_expiry = instant + timedelta(seconds=lease.duration_seconds)
            await asyncio.wait_for(renewed_twice.wait(), ASYNC_COMPLETION_TIMEOUT)
            assert instant >= initial_expiry
            with Session(engine) as session:
                assert (
                    session.get(
                        module.ServiceExecutionOwnership, lease.token
                    ).expires_at
                    > instant
                )

    async def database_failure(_lease):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(limiter, "renew_ownership", database_failure)
    with (
        bind_test_operation("pr_review"),
        pytest.raises(module.ServiceExecutionLeaseLost),
    ):
        async with asyncio.timeout(10), limiter.own("pr_review"):
            await asyncio.Event().wait()


def capacity_process(path, queue, ready, release, instant):
    module = core()
    engine = create_engine(
        f"sqlite:///{path}", connect_args={"autocommit": False, "timeout": 0.2}
    )

    async def run():
        limiter = module.ServiceExecutionCapacity(
            session_factory=RealSQLFactory(engine),
            lease_seconds=2,
        )
        # All processes share one domain instant: this test measures SQL
        # admission, while dedicated tests advance time to verify expiration.
        limiter.clock = lambda: instant
        await asyncio.to_thread(ready.wait, 20)
        with bind_test_operation("pr_review"):
            lease = await limiter.acquire_ownership("pr_review", running=True)
            queue.put(("enter", lease.token))
            if not await asyncio.to_thread(release.wait, 20):
                raise TimeoutError("Parent did not release the test worker")
            await limiter.release_ownership(lease)
            queue.put(("leave", lease.token))

    try:
        asyncio.run(run())
    except BaseException as exc:
        queue.put(("error", repr(exc)))
    finally:
        engine.dispose()


def test_multiple_processes_run_without_a_shared_cap(capacity_db):
    module, _, engine, path = capacity_db
    with Session(engine) as session:
        session.add(AppConfig(key_name="max_concurrent_reviews", key_value="1"))
        session.commit()
    ctx = multiprocessing.get_context("spawn")
    queue = ctx.Queue()
    ready = ctx.Barrier(6)
    release = ctx.Event()
    instant = now_utc()
    workers = [
        ctx.Process(
            target=capacity_process, args=(path, queue, ready, release, instant)
        )
        for _ in range(5)
    ]
    events = []
    try:
        for worker in workers:
            worker.start()
        ready.wait(timeout=20)
        events = [queue.get(timeout=20) for _ in workers]
        assert all(kind == "enter" for kind, _ in events), events
        with Session(engine) as session:
            running = session.scalars(
                select(module.ServiceExecutionOwnership).where(
                    module.ServiceExecutionOwnership.state == "running"
                )
            ).all()
            assert len(running) == len(workers)
    finally:
        release.set()
        for worker in workers:
            if worker.pid is not None:
                worker.join(20)
                if worker.is_alive():
                    worker.terminate()
                    worker.join(5)
    assert all(worker.exitcode == 0 for worker in workers)
    ended = [queue.get(timeout=1) for _ in workers]
    queue.close()
    assert sorted(ended) == sorted(("leave", token) for _, token in events)


@pytest.mark.asyncio
async def test_running_lease_keeps_its_duration_when_runtime_timing_changes(
    capacity_db,
):
    _, limiter, _, _ = capacity_db
    instant = now_utc()
    limiter.clock = lambda: instant
    with bind_test_operation("agent"):
        lease = await limiter.acquire_ownership("agent")
    limiter.lease_seconds = 0.12
    assert await limiter.renew_ownership(lease)
    instant += timedelta(seconds=0.2)
    assert await limiter.renew_ownership(lease)
    await limiter.release_ownership(lease)


@pytest.mark.asyncio
async def test_database_failure_is_not_a_local_capacity_success(capacity_db):
    module, limiter, engine, _ = capacity_db
    module.ServiceExecutionOwnership.__table__.drop(engine)
    with (
        bind_test_operation("agent"),
        pytest.raises(module.ServiceExecutionCapacityError, match="transaction failed"),
    ):
        async with limiter.own("agent"):
            pytest.fail("database failure must prevent execution")


@pytest.mark.asyncio
async def test_completion_joins_inflight_renewal_before_releasing_sql_slot(
    capacity_db, monkeypatch
):
    module, limiter, engine, _ = capacity_db
    instant = now_utc()
    limiter.clock = lambda: instant
    limiter.heartbeat_seconds = 0.01
    renewal_started = asyncio.Event()
    renewal_proceed = asyncio.Event()
    body_complete = asyncio.Event()
    real_renew = limiter.renew_ownership

    async def slow_renew(lease):
        renewal_started.set()
        await renewal_proceed.wait()
        return await real_renew(lease)

    monkeypatch.setattr(limiter, "renew_ownership", slow_renew)

    async def execute():
        with bind_test_operation("agent"):
            async with limiter.own("agent"):
                await body_complete.wait()

    task = asyncio.create_task(execute())
    await asyncio.wait_for(renewal_started.wait(), ASYNC_COMPLETION_TIMEOUT)
    body_complete.set()
    await asyncio.sleep(0.02)
    assert not task.done()
    renewal_proceed.set()
    await asyncio.wait_for(task, ASYNC_COMPLETION_TIMEOUT)
    with Session(engine) as session:
        assert not session.scalars(
            select(module.ServiceExecutionOwnership).where(
                module.ServiceExecutionOwnership.state == "running"
            )
        ).all()


@pytest.mark.asyncio
async def test_owner_can_distinguish_lost_lease_from_user_cancellation(
    capacity_db, monkeypatch
):
    module, limiter, _, _ = capacity_db
    limiter.heartbeat_seconds = 0.01

    async def database_failure(_lease):
        raise RuntimeError("lost coordination")

    monkeypatch.setattr(limiter, "renew_ownership", database_failure)
    observed = []
    with (
        bind_test_operation("agent"),
        pytest.raises(module.ServiceExecutionLeaseLost),
    ):
        async with limiter.own("agent"):
            try:
                await asyncio.sleep(0.2)
            except asyncio.CancelledError:
                observed.append(module.current_service_execution_failure())
                child = asyncio.create_task(asyncio.to_thread(lambda: None))
                await child

                async def inherited_child():
                    return module.current_service_execution_failure()

                assert await asyncio.create_task(inherited_child()) is None
                raise
    assert isinstance(observed[0], RuntimeError)
    assert module.current_service_execution_failure() is None
