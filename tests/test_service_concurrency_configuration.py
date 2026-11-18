"""Service execution capacity and per-user admission remain separate contracts."""

import httpx
import pytest
from pydantic import ValidationError

from backend.api.v1.billing import PlanCreateRequest, PlanUpdateRequest
from backend.core.config import (
    DYNAMIC_CONFIG_GROUPS,
    Settings,
    get_all_dynamic_config_keys,
)
from backend.models.payment_models import Plan
from backend.services.billing_service import BillingError, BillingService
from backend.services.config_center_service import ConfigError, validate_field
from backend.services.config_metadata import field_catalog
from backend.services.legacy_entitlement_service import LegacyEntitlementService
from backend.webui import deps
from tests.billing_webui_fixtures import pricing_app as pricing_fixture
from tests.test_billing_usage_attribution import sql_runtime as runtime_fixture

sql_runtime = runtime_fixture
pricing_app = pricing_fixture


@pytest.mark.parametrize("invalid", [29, 3601])
def test_execution_lease_setting_has_matching_form_bounds(invalid):
    key = "service_execution_lease_seconds"
    with pytest.raises(ValidationError):
        Settings(**{key: invalid})
    with pytest.raises(ConfigError):
        validate_field(field_catalog()["global/" + key], str(invalid), strict=False)


def test_execution_lease_is_registered_once():
    key = "service_execution_lease_seconds"
    assert Settings().service_execution_lease_seconds == 300
    assert get_all_dynamic_config_keys().count(key) == 1
    assert key in DYNAMIC_CONFIG_GROUPS["review_basic"]["keys"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "lang,label",
    [
        ("zh-CN", "任务执行租约时长（秒）"),
        ("en", "Task execution lease duration (seconds)"),
    ],
)
async def test_config_page_renders_lease_in_user_language(pricing_app, lang, label):
    _app, factory, _token = pricing_app
    async with factory() as db:
        from backend.core.config import RETIRED_CORE_TASK_CONFIG_KEYS
        from backend.services.config_center_service import ConfigCenterService

        fields = await ConfigCenterService().describe(
            db, {"sub": "owner1", "role": "super_admin", "user_id": 1}, lang=lang
        )
    by_key = {field["key"]: field for field in fields}
    assert by_key["service_execution_lease_seconds"]["label"] == label
    assert RETIRED_CORE_TASK_CONFIG_KEYS.isdisjoint(by_key)


@pytest.mark.asyncio
async def test_public_and_admin_plan_projections_expose_the_same_user_limit(
    pricing_app, monkeypatch
):
    app, factory, _token = pricing_app

    async def enabled():
        return True

    monkeypatch.setattr(deps, "is_payment_enabled", enabled)
    async with factory() as db:
        db.add(
            Plan(
                name="Concurrency example",
                plan_type="one_time",
                price_cents=100,
                concurrency_limit=3,
            )
        )
        await db.commit()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        for path in ("/api/v1/billing/admin/plans", "/api/v1/billing/plans"):
            response = await client.get(path)
            assert response.status_code == 200, response.text
            row = next(
                row for row in response.json() if row["name"] == "Concurrency example"
            )
            assert row["concurrency_limit"] == 3


def test_plan_api_schema_describes_per_user_cross_feature_scope():
    for schema in (PlanCreateRequest, PlanUpdateRequest):
        description = schema.model_json_schema()["properties"]["concurrency_limit"].get(
            "description", ""
        )
        assert "Per-user" in description
        assert "queued" in description and "terminal outcome" in description


@pytest.mark.asyncio
async def test_plan_counts_queued_running_and_unfinished_pending_across_features(
    sql_runtime,
):
    factory, _engine, _ = sql_runtime
    async with factory() as db:
        await LegacyEntitlementService(db).grant(
            1, {"version": 2, "concurrency_limit": 3}, "test:capacity:1"
        )
        await LegacyEntitlementService(db).grant(
            2, {"version": 2, "concurrency_limit": 3}, "test:capacity:2"
        )
        svc = BillingService(db, policy={"billing_enabled": False})
        queued = await svc.register_operation(1, "queued-pr", "pr_review")
        running = await svc.register_operation(1, "running-issue", "issue_analysis")
        await svc.start_call("running-issue", "actual-issue", "test", "model", "chat")
        pending = await svc.register_operation(1, "pending-agent", "agent")
        await svc.start_call("pending-agent", "actual-agent", "test", "model", "chat")
        pending = await svc.settle_operation("pending-agent")
        assert queued.status == "not_started"
        assert running.status == "running"
        assert pending.status == "pending_reconciliation" and pending.outcome is None
        await db.commit()
    async with factory() as db:
        svc = BillingService(db, policy={"billing_enabled": False})
        with pytest.raises(BillingError) as error:
            await svc.register_operation(1, "fourth-scan", "repo_scan")
        assert error.value.code == "concurrency_limit"
        await svc.register_operation(2, "other-user-agent", "agent")
        await db.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["completed", "failed", "cancelled"])
async def test_terminal_outcome_releases_user_slot_while_bill_remains_pending(
    sql_runtime, outcome
):
    factory, _engine, _ = sql_runtime
    async with factory() as db:
        await LegacyEntitlementService(db).grant(
            1, {"version": 2, "concurrency_limit": 1}, "test:terminal-capacity"
        )
        svc = BillingService(db, policy={"billing_enabled": False})
        await svc.register_operation(1, "ended-agent", "agent")
        await svc.start_call("ended-agent", "unresolved-call", "test", "model", "chat")
        ended = await svc.finish_operation("ended-agent", outcome)
        assert ended.status == "pending_reconciliation" and ended.outcome == outcome
        await db.commit()
    async with factory() as db:
        svc = BillingService(db, policy={"billing_enabled": False})
        admitted = await svc.register_operation(1, "new-pr", "pr_review")
        assert admitted.operation_id == "new-pr"
        await db.commit()


@pytest.mark.asyncio
async def test_resuming_completed_execution_rechecks_user_capacity(sql_runtime):
    factory, _engine, _ = sql_runtime
    async with factory() as db:
        await LegacyEntitlementService(db).grant(
            1, {"version": 2, "concurrency_limit": 1}, "test:resume-capacity"
        )
        svc = BillingService(db, policy={"billing_enabled": False})
        await svc.register_operation(1, "previous-agent", "agent")
        await svc.finish_operation("previous-agent", "completed")
        await svc.register_operation(1, "current-pr", "pr_review")
        await db.commit()
    async with factory() as db:
        svc = BillingService(db, policy={"billing_enabled": False})
        with pytest.raises(BillingError) as error:
            await svc.resume_operation("previous-agent")
        assert error.value.code == "concurrency_limit"
