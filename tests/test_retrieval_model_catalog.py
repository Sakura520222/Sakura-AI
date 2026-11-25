"""Retrieval uses explicit model bindings, encrypted accounts and exact prices."""

import json

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.core.ai_protocol.account_store import (
    ProviderAccount,
    save_account,
    save_role_bindings_raw,
)
from backend.core.ai_protocol.role_config import resolve_auxiliary_model
from backend.core.config import RETIRED_RETRIEVAL_CONFIG_KEYS
from backend.models import database
from backend.models.billing_models import BillingPriceProfile
from backend.services.billing_service import BillingError, BillingService
from backend.services.config_backup_service import export_config_backup
from tests.test_billing_settlement import PRICE


@pytest_asyncio.fixture
async def catalog_db(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as connection:
        await connection.run_sync(
            database.Base.metadata.create_all,
            tables=[
                database.AppConfig.__table__,
                database.ConfigRevision.__table__,
                BillingPriceProfile.__table__,
            ],
        )
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(database, "async_session", sessions)
    try:
        yield sessions
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider_id", "api_base"),
    [
        ("siliconflow", "https://api.siliconflow.cn/v1"),
        ("custom", "https://gateway.example.test/v1"),
    ],
)
async def test_catalog_roles_share_one_encrypted_account_and_require_exact_prices(
    catalog_db,
    provider_id,
    api_base,
):
    models = {
        "embedding": "BAAI/bge-m3",
        "rerank": "BAAI/bge-reranker-v2-m3",
    }
    account = await save_account(
        ProviderAccount(
            id="retrieval-account",
            name="Fixture retrieval",
            provider_id=provider_id,
            api_base=api_base,
            api_key="same-opaque-key",
            models=list(models.values()),
            default_model=models["embedding"],
        )
    )
    await save_role_bindings_raw(
        {
            role: {"primary": {"account": account.id, "model": model}}
            for role, model in models.items()
        }
    )
    async with catalog_db() as session:
        service = BillingService(session)
        unbound = await service.publish_price(
            provider_id, models["embedding"], "embedding", PRICE, actor_id=1
        )
        await session.commit()
        assert (await session.get(BillingPriceProfile, unbound.id)).account_id is None
        price = await service._price(
            provider_id,
            models["embedding"],
            "embedding",
            account_id=account.id,
        )
        assert price is None
        configs = {
            row.key_name: row.key_value
            for row in (await session.scalars(select(database.AppConfig))).all()
        }
        assert set(configs).isdisjoint(RETIRED_RETRIEVAL_CONFIG_KEYS)
        assert sum(key.startswith("ai_account.") for key in configs) == 1
        assert "same-opaque-key" not in str(configs)
        assert "same-opaque-key" not in json.dumps(
            await export_config_backup(session, "all")
        )

    embedding = await resolve_auxiliary_model("embedding")
    rerank = await resolve_auxiliary_model("rerank")
    assert embedding.account_id == rerank.account_id == account.id
    assert embedding.provider.id == rerank.provider.id == provider_id
    assert embedding.credential == rerank.credential == "same-opaque-key"
    assert embedding.model.embedding_dimensions == 1024
    assert rerank.model.rerank_path == "rerank"


@pytest.mark.asyncio
async def test_invalid_non_token_row_cannot_admit_a_model_call(
    catalog_db,
):
    config = {**PRICE, "unit": "documents", "unit_price": "0.25"}
    async with catalog_db() as session:
        row = BillingPriceProfile(
            provider_id="siliconflow",
            account_id=None,
            model_id="fixture-model",
            call_kind="rerank",
            config=config,
            actor_id=1,
        )
        session.add(row)
        await session.flush()
        service = BillingService(session)
        assert await service._price("siliconflow", "fixture-model", "rerank") is None
        assert (await session.get(BillingPriceProfile, row.id)).config[
            "unit_price"
        ] == "0.25"
        with pytest.raises(BillingError, match="must use provider-reported tokens"):
            await service.publish_price(
                "siliconflow", "fixture-model", "rerank", config, actor_id=1
            )
