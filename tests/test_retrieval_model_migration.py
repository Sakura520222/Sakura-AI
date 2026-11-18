"""The model catalog supersedes legacy retrieval settings and price selection."""

import json

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.core.ai_protocol.role_config import resolve_auxiliary_model
from backend.models import database
from backend.models.billing_models import BillingPriceProfile
from backend.services.billing_service import BillingError, BillingService
from backend.services.config_backup_service import export_config_backup
from backend.services.retrieval_model_migration import (
    LEGACY_RETRIEVAL_KEYS,
    migrate_retrieval_model_config,
)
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
async def test_legacy_models_share_one_encrypted_account_and_keep_original_prices(
    catalog_db,
):
    old = {
        "embedding_provider": "siliconflow",
        "embedding_model": "BAAI/bge-m3",
        "embedding_base_url": "https://api.siliconflow.cn/v1",
        "embedding_api_key": "same-opaque-key",
        "rerank_provider": "siliconflow",
        "rerank_model": "BAAI/bge-reranker-v2-m3",
        "rerank_base_url": "https://api.siliconflow.cn/v1/rerank",
        "rerank_api_key": "same-opaque-key",
    }
    async with catalog_db() as session:
        session.add_all(
            database.AppConfig(key_name=key, key_value=value)
            for key, value in old.items()
        )
        service = BillingService(session)
        original = await service.publish_price(
            "siliconflow", old["embedding_model"], "embedding", PRICE, actor_id=1
        )
        await session.commit()
        changes = await migrate_retrieval_model_config(session)
        await session.commit()
        assert changes["embedding"]["state"] == "migrated"
        assert changes["rerank"]["account_id"] == changes["embedding"]["account_id"]
        assert changes["embedding"]["legacy_price_profile_id"] == original.id
        assert await migrate_retrieval_model_config(session) == {}
        assert (await session.get(BillingPriceProfile, original.id)).account_id is None
        price = await service._price(
            "siliconflow",
            old["embedding_model"],
            "embedding",
            account_id=changes["embedding"]["account_id"],
        )
        assert price.config == original.config
        assert price.id != original.id
        configs = {
            row.key_name: row.key_value
            for row in (await session.scalars(select(database.AppConfig))).all()
        }
        assert set(configs).isdisjoint(LEGACY_RETRIEVAL_KEYS)
        assert sum(key.startswith("ai_account.") for key in configs) == 1
        assert "same-opaque-key" not in str(configs)
        assert "same-opaque-key" not in json.dumps(
            await export_config_backup(session, "all")
        )

    embedding = await resolve_auxiliary_model("embedding")
    rerank = await resolve_auxiliary_model("rerank")
    assert embedding.account_id == rerank.account_id
    assert embedding.credential == rerank.credential == "same-opaque-key"
    assert embedding.model.embedding_dimensions == 1024
    assert rerank.model.rerank_path == "rerank"


@pytest.mark.asyncio
async def test_historical_non_token_rate_remains_readable_without_admitting_new_model_calls(
    catalog_db,
):
    config = {**PRICE, "unit": "documents", "unit_price": "0.25"}
    async with catalog_db() as session:
        row = BillingPriceProfile(
            provider_id="siliconflow",
            account_id=None,
            model_id="historical-model",
            call_kind="rerank",
            version=1,
            config=config,
            actor_id=1,
        )
        session.add(row)
        await session.flush()
        service = BillingService(session)
        assert await service._price("siliconflow", "historical-model", "rerank") is None
        assert (await session.get(BillingPriceProfile, row.id)).config[
            "unit_price"
        ] == "0.25"
        with pytest.raises(BillingError, match="must use provider-reported tokens"):
            await service.publish_price(
                "siliconflow", "historical-model", "rerank", config, actor_id=1
            )
