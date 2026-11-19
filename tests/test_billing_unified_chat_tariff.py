"""Unified current tariffs retain real streamed Usage and frozen call fees."""

from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.models.ai_usage_models import AIUsageRecord
from backend.models.billing_models import (
    BillingCallAttempt,
    BillingPriceProfile,
    BillingUsageCharge,
    BillingWallet,
)
from backend.services.ai_usage_service import (
    ProviderUsageMeter,
    finish_billing_operation,
)
from backend.services.billing_configuration_service import (
    validate_billing_configuration,
)
from backend.services.billing_context import BillingContext, bind_billing_context
from backend.services.billing_service import BillingService
from tests.test_billing_credits_api import TEST_PRICE
from tests.test_billing_credits_api import billing_client as client_fixture
from tests.test_billing_settlement import PRICE
from tests.test_billing_usage_attribution import complete_usage, fund_and_price
from tests.test_billing_usage_attribution import sql_runtime as runtime_fixture
from tests.test_billing_wallet import db as wallet_fixture

db = wallet_fixture
sql_runtime = runtime_fixture
billing_client = client_fixture


@pytest.mark.asyncio
async def test_stream_and_nonstream_meter_share_one_quote_but_keep_real_call_kind(
    sql_runtime,
):
    factory, engine, _ = sql_runtime
    await fund_and_price(factory)
    context = BillingContext(1, str(uuid4()), "agent", {"task_id": 4})
    with bind_billing_context(context):
        for kind in ("chat", "chat_stream"):
            async with ProviderUsageMeter(
                provider_id="provider",
                model_id="model",
                protocol_family="openai_compatible",
                call_kind=kind,
                role="agent",
                logical_call_id="same-operation-model-call",
            ) as meter:
                meter.usage = complete_usage()
        await finish_billing_operation("completed")
    with Session(engine) as session:
        usages = session.scalars(select(AIUsageRecord).order_by(AIUsageRecord.id)).all()
        attempts = session.scalars(select(BillingCallAttempt)).all()
        charges = session.scalars(select(BillingUsageCharge)).all()
        assert [row.call_kind for row in usages] == ["chat", "chat_stream"]
        assert {row.call_kind for row in attempts} == {"chat", "chat_stream"}
        assert len(charges) == 2
        assert len({row.price_profile_id for row in charges}) == 1
        assert {row.snapshot["call_kind"] for row in charges} == {"chat", "chat_stream"}
        assert {row.snapshot["pricing_call_kind"] for row in charges} == {"chat"}
        assert session.get(BillingWallet, 1).balance_units == 99_688_000


@pytest.mark.asyncio
async def test_stream_kind_updates_the_same_current_price(billing_client):
    client, sessions = billing_client
    headers = {"x-test-identity": "operator"}
    for kind in ("chat", "chat_stream"):
        response = await client.post(
            "/api/v1/billing/admin/pricing",
            headers=headers,
            json={
                "provider_id": "p",
                "model_id": "m",
                "call_kind": kind,
                "config": TEST_PRICE,
            },
        )
        assert response.status_code == 200
    async with sessions() as session:
        profiles = (await session.execute(select(BillingPriceProfile))).scalars().all()
        assert [row.call_kind for row in profiles] == ["chat"]


@pytest.mark.asyncio
async def test_activation_requires_only_one_model_tariff_per_account(db, monkeypatch):
    async def chain(role):
        return SimpleNamespace(
            candidates=[
                SimpleNamespace(
                    provider=SimpleNamespace(id="p"),
                    model=SimpleNamespace(model_id="m"),
                    account_id=account,
                )
                for account in ("primary", "fallback")
            ]
        )

    async def setting(key, **kwargs):
        return False if key == "enable_context_compression" else "none"

    monkeypatch.setattr(
        "backend.core.ai_protocol.role_config.resolve_role_from_config", chain
    )
    monkeypatch.setattr(
        "backend.services.billing_configuration_service.get_dynamic_config", setting
    )
    for account in ("primary", "fallback"):
        await BillingService(db).publish_price(
            "p", "m", "chat", PRICE, actor_id=1, account_id=account
        )
    await validate_billing_configuration(db, {"billing_enabled": True})
