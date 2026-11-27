"""Exercise concurrent PR activity writers with native row and foreign-key locks."""

import asyncio

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from backend.core.time_service import now_utc
from backend.models import database
from backend.models.activity_observability_models import (
    ActivityInvocation,
    ActivityInvocationWorkUnit,
    ActivityModelAttempt,
    ActivityObservabilityEvent,
    ActivityPublication,
)
from backend.services.activity_observability.attempt_service import AttemptService
from backend.services.activity_observability.contracts import (
    InvocationContext,
    RoleConfigSnapshot,
)
from backend.services.activity_observability.integration_service import (
    ActivityIntegrationService,
)
from backend.services.activity_observability.outbox_service import (
    append_event_and_outbox,
)
from backend.services.activity_observability.publication_service import (
    PublicationService,
)
from backend.services.activity_observability.service import ActivityObservabilityService

pytest_plugins = ("tests.test_schema_generation_live_db",)


@pytest.mark.asyncio
async def test_parallel_review_lanes_finish_with_usage_and_publication(
    native_engines, monkeypatch
):
    engine, _unused = native_engines
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(database, "async_engine", engine)
    monkeypatch.setattr(database, "async_session", factory)
    await database.create_tables_async()

    service = ActivityObservabilityService()
    integration = ActivityIntegrationService()
    attempts = AttemptService()
    publisher = PublicationService(session_factory=factory, recipient_user_ids=())
    activity = await service.get_or_create_session(
        source_system_instance="github.com",
        repository_external_id="activity-lock-fixture",
        resource_type="pr",
        resource_number="37",
        repo_full_name="fixture/review",
    )
    trigger = await service.create_delivery_trigger(
        activity.id, "fixture-delivery", "a" * 40, "b" * 40
    )
    invocation = await service.create_invocation(activity.id, (trigger.id,))
    snapshot = RoleConfigSnapshot(
        role="reviewer",
        requested_provider="fixture",
        requested_model="parallel-review",
        requested_thinking_mode=None,
        candidate_chain=(("fixture", "parallel-review"),),
        account_id="fixture-account",
        protocol_family="openai_chat",
        endpoint_fingerprint="c" * 64,
        config_snapshot_version=1,
        captured_at=now_utc(),
    )
    main = await service.create_work_unit(
        invocation.id, "main", "primary_required", True, snapshot
    )
    candidate = {"provider_id": "fixture", "model_id": "parallel-review"}

    def context(unit):
        return InvocationContext(invocation.id, unit.id, None, snapshot, activity.id)

    async def review_lane(name, input_tokens):
        execution = await integration.start_auxiliary_execution(
            session_id=activity.id,
            invocation_id=invocation.id,
            role=name,
            role_snapshot=snapshot,
        )
        status = "failed"
        try:
            attempt = await attempts.begin_attempt(
                execution.invocation_context,
                name,
                "primary",
                name,
                candidate,
                candidate,
                execution.revision_id,
            )
            await attempts.first_token(attempt.id)
            for _ in range(20):
                await attempts.record_reasoning_event(
                    attempt.id,
                    event_type="reasoning_delta",
                    availability="provider_exposed",
                )
            await attempts.finish(
                attempt.id, raw_usage={"input_tokens": input_tokens, "output_tokens": 7}
            )
            status = "completed"
        finally:
            await execution.finish(status)

    async def event_lane():
        for _ in range(20):
            async with factory.begin() as db:
                await append_event_and_outbox(
                    db,
                    session_id=activity.id,
                    invocation_id=invocation.id,
                    work_unit_id=main.id,
                    event_type="fixture_event",
                    visibility="internal",
                    payload={},
                    recipient_user_ids=(),
                )

    async def publish_review():
        result = await publisher.create_work_unit_result(
            context=context(main),
            result_kind="review",
            payload={},
            requires_publication=True,
        )
        pending = await publisher.create_pending(
            result.id, "pr_review", "pr:fixture/review:37"
        )
        claimed = await publisher.mark_sending(pending.id)
        assert claimed is not None
        await publisher.mark_succeeded(
            pending.id,
            claim_token=claimed.claim_token,
            external_id="37",
            external_url="https://github.com/fixture/review/pull/37#pullrequestreview-37",
        )

    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(review_lane("review_standards", 11))
        tasks.create_task(review_lane("review_spec", 13))
        tasks.create_task(review_lane("summary", 17))
        tasks.create_task(event_lane())
        tasks.create_task(publish_review())
    await service.finish_work_unit(main.id, "completed")

    async with factory() as db:
        current = await db.get(ActivityInvocation, invocation.id)
        assert current.status == "completed"
        units = (await db.execute(select(ActivityInvocationWorkUnit))).scalars().all()
        assert len(units) == 4 and all(unit.status == "completed" for unit in units)
        rows = (await db.execute(select(ActivityModelAttempt))).scalars().all()
        assert {
            row.purpose: (row.status, row.input_tokens, row.output_tokens)
            for row in rows
        } == {
            "review_standards": ("completed", 11, 7),
            "review_spec": ("completed", 13, 7),
            "summary": ("completed", 17, 7),
        }
        publication = (await db.execute(select(ActivityPublication))).scalar_one()
        assert (
            publication.status,
            publication.attempt_count,
            publication.external_object_id,
        ) == ("succeeded", 1, "37")
        events = (
            (
                await db.execute(
                    select(ActivityObservabilityEvent).order_by(
                        ActivityObservabilityEvent.event_sequence
                    )
                )
            )
            .scalars()
            .all()
        )
        assert [event.event_sequence for event in events] == list(
            range(1, len(events) + 1)
        )
        assert sum(event.event_type == "attempt_completed" for event in events) == 3
        assert sum(event.event_type == "fixture_event" for event in events) == 20
