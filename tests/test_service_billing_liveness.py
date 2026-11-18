"""Recovery respects live workers and the gap before financial finalization."""

import asyncio
from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.dialects import mysql
from sqlalchemy.orm import Session

from backend.core.time_service import now_utc
from backend.models import database
from backend.models.billing_models import BillingOperation
from backend.models.scan_models import RepoScan, ScanStatus
from backend.models.telegram_models import TelegramUser
from backend.services.ai_usage_service import (
    admit_billing_operation,
    finish_billing_operation,
)
from backend.services.billing_context import BillingContext, bind_billing_context
from backend.services.billing_service import BillingService
from backend.services.service_execution_capacity import (
    has_live_service_execution_ownership,
)
from tests.test_service_execution_capacity import capacity_db as capacity_fixture

capacity_db = capacity_fixture


@pytest.fixture
def billing_capacity(capacity_db, monkeypatch):
    _, limiter, engine, _ = capacity_db
    # Recovery compares the owner's lease with billing timestamps. Keep both
    # on one domain instant so slow SQL setup cannot expire a live fixture.
    instant = limiter.clock()
    limiter.clock = lambda: instant
    monkeypatch.setattr("backend.services.billing_service.now_utc", limiter.clock)
    monkeypatch.setattr(
        "backend.services.service_execution_capacity.now_utc", limiter.clock
    )
    with Session(engine) as db:
        db.add(TelegramUser(id=1, github_username="owner"))
        db.commit()

    async def setting(key, **kwargs):
        return {
            "billing_enabled": False,
            "billing_charge_failed_operations": False,
            "billing_charge_failed_calls": False,
            "billing_initial_reserve_credits": "0",
            "billing_reservation_ttl_seconds": 3600,
        }.get(key)

    monkeypatch.setattr("backend.services.billing_service.get_dynamic_config", setting)
    monkeypatch.setattr(database, "async_session", limiter.session_factory)
    return limiter, engine


@pytest.mark.asyncio
@pytest.mark.parametrize("running", [False, True])
@pytest.mark.parametrize("recovery_delay", [0, 2.1])
async def test_recovery_does_not_fail_expired_billing_with_live_owner(
    billing_capacity, running, recovery_delay
):
    limiter, engine = billing_capacity
    context = BillingContext(1, str(uuid4()), "agent", {})
    with bind_billing_context(context):
        await admit_billing_operation()
        ownership = await limiter.acquire_ownership("agent")
        if running:
            assert await limiter.renew_ownership(ownership, running=True)
        await asyncio.sleep(recovery_delay)
        with Session(engine) as db:
            db.get(BillingOperation, context.operation_id).expires_at = (
                now_utc() - timedelta(days=1)
            )
            db.commit()
        async with limiter.session_factory() as db:
            service = BillingService(db)
            assert await service.recover_operations(dry_run=True) == []
            assert await service.recover_operations(dry_run=False) == []
            await db.commit()
        with Session(engine) as db:
            assert db.get(BillingOperation, context.operation_id).outcome is None
        await limiter.release_ownership(ownership)
        async with limiter.session_factory() as db:
            report = await BillingService(db).recover_operations(dry_run=False)
            assert [item["operation_id"] for item in report] == [context.operation_id]
            await db.commit()
        with Session(engine) as db:
            assert db.get(BillingOperation, context.operation_id).outcome == "failed"


@pytest.mark.asyncio
async def test_recovery_live_owners_do_not_starve_batch_of_abandoned_work(
    billing_capacity,
):
    limiter, engine = billing_capacity
    live = BillingContext(1, "a-live", "agent", {})
    with bind_billing_context(live):
        await admit_billing_operation()
        ownership = await limiter.acquire_ownership("agent")
    with bind_billing_context(BillingContext(1, "z-abandoned", "pr_review", {})):
        await admit_billing_operation()
    with Session(engine) as db:
        for row in db.scalars(select(BillingOperation)):
            row.expires_at = now_utc() - timedelta(days=1)
        db.commit()
    async with limiter.session_factory() as db:
        report = await BillingService(db).recover_operations(limit=1, dry_run=False)
        assert [item["operation_id"] for item in report] == ["z-abandoned"]
        await db.commit()
    await limiter.release_ownership(ownership)


@pytest.mark.asyncio
async def test_service_exit_renews_billing_until_outer_finalization(billing_capacity):
    limiter, engine = billing_capacity
    context = BillingContext(1, str(uuid4()), "agent", {})
    with bind_billing_context(context):
        async with limiter.own("agent"):
            with Session(engine) as db:
                db.get(BillingOperation, context.operation_id).expires_at = (
                    now_utc() - timedelta(days=1)
                )
                db.commit()
        async with limiter.session_factory() as db:
            assert await BillingService(db).recover_operations(dry_run=False) == []
            await db.commit()
        with Session(engine) as db:
            row = db.get(BillingOperation, context.operation_id)
            assert row.outcome is None and row.expires_at > now_utc()
        await finish_billing_operation("completed")
    with Session(engine) as db:
        assert db.get(BillingOperation, context.operation_id).outcome == "completed"


@pytest.mark.asyncio
@pytest.mark.parametrize("feature", ["chat", "memory_reflection", "repo_scan"])
async def test_lazy_admission_is_protected_from_recovery_for_long_calls(
    billing_capacity, feature
):
    limiter, engine = billing_capacity
    context = BillingContext(
        1 if feature != "memory_reflection" else None,
        str(uuid4()),
        feature,
        {},
        "independent_repository_memory_maintenance"
        if feature == "memory_reflection"
        else None,
    )
    with bind_billing_context(context):
        async with limiter.own(feature, admit_billing=False):
            with Session(engine) as db:
                assert db.get(BillingOperation, context.operation_id) is None
            await admit_billing_operation()
            with Session(engine) as db:
                row = db.get(BillingOperation, context.operation_id)
                row.expires_at = now_utc() - timedelta(seconds=1)
                db.commit()
            async with limiter.session_factory() as db:
                assert await BillingService(db).recover_operations(dry_run=False) == []
                await db.commit()
        await finish_billing_operation("completed")
    with Session(engine) as db:
        assert db.get(BillingOperation, context.operation_id).outcome == "completed"


@pytest.mark.asyncio
async def test_scan_holds_ownership_from_claim_through_publication(
    billing_capacity, monkeypatch
):
    from backend.workers import scan_worker

    limiter, engine = billing_capacity
    context = BillingContext(
        None,
        "long-scan",
        "repo_scan",
        {"repo_full_name": "owner/project", "scan_id": 1},
        "scheduled_or_unbound_repo_scan",
    )
    with Session(engine) as db:
        db.add(
            RepoScan(
                id=1,
                repo_name="owner/project",
                repo_owner="owner",
                trigger_type="scheduled",
                billing_operation_id=context.operation_id,
            )
        )
        db.commit()

    async def run_claimed(_worker, scan_id, _repo_name, _triggered_by, pinned_commit):
        assert pinned_commit is None
        async with limiter.session_factory() as db:
            row = await db.get(RepoScan, scan_id)
            assert row.status == ScanStatus.INDEXING.value
            assert await has_live_service_execution_ownership(db, context.operation_id)
            assert await db.get(BillingOperation, context.operation_id) is None
        await admit_billing_operation()
        await _worker._update_scan(scan_id, status=ScanStatus.COMPLETED.value)

    monkeypatch.setattr(scan_worker, "service_execution_scope", limiter.own)
    monkeypatch.setattr(scan_worker.ScanWorker, "_run_claimed_scan", run_claimed)
    worker = scan_worker.ScanWorker.__new__(scan_worker.ScanWorker)
    await worker.process_scan(1)
    async with limiter.session_factory() as db:
        assert not await has_live_service_execution_ownership(db, context.operation_id)
        assert (
            await db.get(BillingOperation, context.operation_id)
        ).outcome == "completed"


@pytest.mark.asyncio
async def test_resuming_old_execution_renews_admission_before_ownership(
    billing_capacity,
):
    limiter, _ = billing_capacity
    async with limiter.session_factory() as db:
        service = BillingService(db)
        await service.register_operation(1, "resume", "agent")
        await service.finish_operation("resume", "completed")
        row = await db.get(BillingOperation, "resume")
        row.expires_at = now_utc() - timedelta(days=1)
        await db.commit()
        await service.resume_operation("resume")
        assert row.outcome is None and row.expires_at > now_utc()
        await db.commit()
        assert await service.recover_operations(dry_run=False) == []


@pytest.mark.asyncio
async def test_native_owner_recovery_uses_current_read_after_old_snapshot(
    billing_capacity,
):
    limiter, _ = billing_capacity
    statements = []

    class CurrentReadRecorder:
        async def execute(self, statement):
            statements.append(str(statement.compile(dialect=mysql.dialect())))
            async with limiter.session_factory() as db:
                return await db.execute(statement)

    assert not await has_live_service_execution_ownership(
        CurrentReadRecorder(), "missing", for_update=True
    )
    assert "FOR UPDATE" in statements[0]
