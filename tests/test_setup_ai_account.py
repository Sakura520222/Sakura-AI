"""Setup verifies a model and puts it in the runtime's existing catalog."""

import json
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.core import setup_service
from backend.core.ai_protocol.account_store import (
    get_account,
    get_role_bindings,
    initialize_main_account,
)
from backend.core.ai_protocol.role_config import CHAT_ROLES, resolve_role_from_config
from backend.core.setup_ai import SetupAIAccount
from backend.models import database
from backend.services.config_backup_service import export_config_backup


@pytest.mark.asyncio
async def test_setup_missing_or_invalid_model_cannot_mark_completed(monkeypatch):
    service = setup_service.SetupService()
    monkeypatch.setattr(service, "init_database", AsyncMock())
    monkeypatch.setattr(service, "save_configs_to_db", AsyncMock())
    monkeypatch.setattr(service, "create_admin_user", AsyncMock())
    mark = Mock()
    monkeypatch.setattr(setup_service, "mark_setup_completed", mark)
    config = {
        "DATABASE_URL": "mysql+asyncmy://db.example/sakura",
        "ADMIN_GITHUB_USERNAME": "admin",
        "GITHUB_OAUTH_CLIENT_ID": "fixture",
        "GITHUB_OAUTH_CLIENT_SECRET": "oauth-fixture",
        "GITHUB_OAUTH_REDIRECT_URI": "https://example.test/auth/callback",
    }
    provider = SetupAIAccount(
        provider_id="custom", protocol="openai-compatible", model="fixture"
    )
    monkeypatch.setattr(
        SetupAIAccount,
        "probe",
        AsyncMock(return_value={"success": False, "code": "auth_invalid"}),
    )
    assert (await service.complete_setup(config, ai_account=provider))[
        "code"
    ] == "auth_invalid"
    service.init_database.assert_not_awaited()
    assert (await service.complete_setup(config))["code"] == "missing_ai_account"
    mark.assert_not_called()
    service.create_admin_user.assert_not_awaited()


@pytest.mark.asyncio
async def test_verified_account_and_legacy_export_use_encrypted_storage(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite://")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(
                database.Base.metadata.create_all,
                tables=[
                    database.AppConfig.__table__,
                    database.ConfigRevision.__table__,
                ],
            )
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        monkeypatch.setattr(database, "async_session", sessions)
        model = SetupAIAccount.model_validate(
            {
                "provider_id": "custom",
                "protocol": "openai-compatible",
                "api_base": "https://example.test/v1",
                "api_key": "verified-opaque-token",
                "model": "test-model",
            }
        )
        await initialize_main_account(model.to_provider_account())
        await initialize_main_account(model.to_provider_account())
        role = (await get_role_bindings())["main"].primary
        assert role.model == "test-model"
        for model_role in CHAT_ROLES:
            chain = await resolve_role_from_config(model_role)
            assert [candidate.account_id for candidate in chain.candidates] == [role.account]
        account = await get_account(role.account)
        assert account.api_key == "verified-opaque-token"
        assert account.to_public_dict()["api_key"] == "****"
        async with sessions() as session:
            accounts = (
                await session.scalars(
                    select(database.AppConfig).where(
                        database.AppConfig.key_name.startswith("ai_account.")
                    )
                )
            ).all()
            assert len(accounts) == 1
            assert "verified-opaque-token" not in accounts[0].key_value
            legacy = account.to_dict() | {
                "id": "acc_legacy",
                "api_key": "legacy-opaque-token",
            }
            session.add(
                database.AppConfig(
                    key_name="ai_account.acc_legacy", key_value=json.dumps(legacy)
                )
            )
            await session.commit()
            backup = json.dumps(await export_config_backup(session, "ai"))
            assert "verified-opaque-token" not in backup
            assert "legacy-opaque-token" not in backup
            assert (await get_account("acc_legacy")).api_key == "legacy-opaque-token"
    finally:
        await engine.dispose()
