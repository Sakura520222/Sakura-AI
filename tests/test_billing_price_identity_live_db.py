"""Native exact current price lookup and concurrent first saves."""

import asyncio
import os

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.models.billing_models import BillingPriceProfile
from backend.services.billing_service import BillingService

PRICE = {
    "currency": "USD",
    "settlement_currency": "USD",
    "fx_rate": "1",
    "markup": "1",
    "credits_per_currency_unit": "1",
    "unit": "tokens",
    "input_price": "1",
    "output_price": "1",
}


@pytest_asyncio.fixture(params=["sqlite", "native"])
async def price_sessions(request, tmp_path):
    if request.param == "sqlite":
        url = f"sqlite+aiosqlite:///{(tmp_path / 'prices.db').as_posix()}"
    else:
        url = os.environ.get("BILLING_IDENTITY_TEST_DATABASE_URL")
        if not url:
            pytest.skip("No isolated native pricing database configured")
        parsed = make_url(url)
        if parsed.database != "sakura_notification_test" or parsed.host not in {
            "localhost",
            "127.0.0.1",
        }:
            pytest.fail(
                "Pricing identity tests require the isolated localhost CI database"
            )
    engine = create_async_engine(url)
    table = BillingPriceProfile.__table__
    async with engine.begin() as connection:
        await connection.run_sync(lambda db: table.drop(db, checkfirst=True))
        await connection.run_sync(lambda db: table.create(db))
    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        async with engine.begin() as connection:
            await connection.run_sync(lambda db: table.drop(db, checkfirst=True))
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "dimension,other",
    [
        ("provider", "provider-a"),
        ("account", "account-a"),
        ("model", "model-a"),
        ("model", "Model-A "),
        ("model", "Módel-A"),
    ],
)
async def test_price_selection_is_exact(price_sessions, dimension, other):
    sessions = price_sessions
    first = {"provider": "Provider-A", "account": "Account-A", "model": "Model-A"}
    second = {**first, dimension: other}
    async with sessions() as db:
        billing = BillingService(db)
        profiles = []
        for identity, price in ((first, "1"), (second, "9")):
            config = {**PRICE, "input_price": price}
            profiles.append(
                await billing.publish_price(
                    identity["provider"],
                    identity["model"],
                    "chat",
                    config,
                    account_id=identity["account"],
                    actor_id=1,
                )
            )
            await db.commit()
        for identity, expected in zip((first, second), profiles, strict=True):
            selected = await billing._price(
                identity["provider"],
                identity["model"],
                "chat_stream",
                account_id=identity["account"],
            )
            assert selected.id == expected.id
            assert (selected.provider_id, selected.account_id, selected.model_id) == (
                identity["provider"],
                identity["account"],
                identity["model"],
            )
        assert (
            await billing._price(
                "missing-provider", "Model-A", "chat", account_id="Account-A"
            )
            is None
        )


@pytest.mark.asyncio
async def test_concurrent_first_saves_share_one_current_price(price_sessions):
    sessions = price_sessions

    async def save(value):
        async with sessions() as db:
            profile = await BillingService(db).publish_price(
                "provider",
                "model",
                "chat",
                {**PRICE, "input_price": value},
                account_id="first-save",
                actor_id=1,
            )
            await db.commit()
            return profile.id

    assert len(set(await asyncio.gather(save("2"), save("3")))) == 1
    async with sessions() as db:
        profile = (await db.scalars(select(BillingPriceProfile))).one()
        assert profile.config["input_price"] in {"2", "3"}


@pytest.mark.asyncio
async def test_existing_session_refreshes_current_price_after_admin_saves(
    price_sessions,
):
    sessions = price_sessions
    identity = ("Provider-A", "Model-A", "chat")
    async with sessions() as reader:
        billing = BillingService(reader)
        first = await billing.publish_price(*identity, PRICE, actor_id=1)
        await reader.commit()
        assert first.config["input_price"] == "1"
        assert await reader.scalar(select(BillingPriceProfile.id)) == first.id
        async with sessions() as writer:
            await BillingService(writer).publish_price(
                *identity, {**PRICE, "input_price": "9"}, actor_id=1
            )
            await writer.commit()
        updated = await billing._price(*identity)
        assert updated is first and first.config["input_price"] == "9"
