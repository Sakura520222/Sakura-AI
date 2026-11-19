"""Offline checks for the configured native smoke's reader and dispatch fence."""

from __future__ import annotations

import json

import httpx
import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from backend.core import bootstrap
from backend.models import database
from backend.models.database import AppConfig, ConfigRevision
from sandboxer.tests.integration.codex_live_catalog import (
    NativeFixtureError,
    configured_route,
)
from sandboxer.tests.integration.test_codex_native_text_turn import _SingleSend


@pytest.fixture
def catalog(monkeypatch, tmp_path):
    from backend.core.ai_protocol.account_store import protect_account_config

    path = tmp_path / "catalog.sqlite"
    engine = create_engine(f"sqlite:///{path}")
    AppConfig.__table__.create(engine)
    ConfigRevision.__table__.create(engine)
    values = {
        "ai_role_bindings": {
            "main": {"primary": {"account": "fixture", "model": "gpt-5.5"}}
        },
        "ai_account.fixture": {
            "id": "fixture",
            "name": "fixture",
            "provider_id": "custom",
            "protocol": "openai_responses",
            "api_base": "https://example.test/v1/",
            "api_key": "synthetic-only",
            "models": ["gpt-5.5"],
            "enabled": True,
        },
    }
    material = "isolated-catalog-fixture-key"
    with Session(engine) as db:
        db.add(
            AppConfig(
                key_name="ai_role_bindings",
                key_value=json.dumps(values["ai_role_bindings"]),
            )
        )
        db.add(
            AppConfig(
                key_name="ai_account.fixture",
                key_value=protect_account_config(
                    json.dumps(values["ai_account.fixture"]), key_material=material
                ),
            )
        )
        db.add(AppConfig(key_name="star_aid_token_encryption_key", key_value=material))
        db.add(AppConfig(key_name="ai_api_timeout_seconds", key_value="37"))
        db.commit()
    monkeypatch.setattr(
        bootstrap,
        "read_connection_config",
        lambda: {"database_url": f"sqlite+aiosqlite:///{path}"},
    )
    yield engine
    engine.dispose()


@pytest.mark.asyncio
async def test_configured_loader_resolves_selected_role_and_restores_isolated_ledger_factory(
    catalog, monkeypatch
):
    audit_factory = object()
    monkeypatch.setattr(database, "async_session", audit_factory)
    from backend.core.config import get_settings

    settings = get_settings()
    monkeypatch.setattr(
        settings, "star_aid_token_encryption_key", "fixture-process-key"
    )
    route = await configured_route("agent_team")
    selected = route.candidate
    assert route.read_idle == 37.0
    assert settings.star_aid_token_encryption_key == "fixture-process-key"
    assert selected.account_id == "fixture" and selected.model.model_id == "gpt-5.5"
    assert selected.credential == "synthetic-only"
    assert database.async_session is audit_factory
    with Session(catalog) as db:
        assert len(db.scalars(select(AppConfig)).all()) == 4


@pytest.mark.asyncio
async def test_configured_catalog_rejects_writes_even_through_raw_connection(
    catalog, monkeypatch
):
    from backend.core.ai_protocol import role_config

    resolve = role_config.resolve_role_from_config

    async def probe(role):
        async with database.async_session() as session:
            with pytest.raises(NativeFixtureError, match="only permits reads"):
                await session.execute(text("DELETE FROM app_config"))
            connection = await session.connection()
            with pytest.raises(DBAPIError):
                await connection.exec_driver_sql("DELETE FROM app_config")
        return await resolve(role)

    monkeypatch.setattr(role_config, "resolve_role_from_config", probe)
    assert (await configured_route("main")).candidate.account_id == "fixture"
    with Session(catalog) as db:
        assert len(db.scalars(select(AppConfig)).all()) == 4


@pytest.mark.asyncio
async def test_opt_in_transport_blocks_second_request_before_sending():
    sent = []

    def endpoint(request):
        sent.append(request)
        return httpx.Response(200)

    transport = _SingleSend(httpx.MockTransport(endpoint), lambda _: None)
    async with httpx.AsyncClient(transport=transport) as client:
        await client.post("https://example.test/v1/responses")
        with pytest.raises(NativeFixtureError, match="more than one"):
            await client.post("https://example.test/v1/responses")
    assert transport.sent == len(sent) == 1


@pytest.mark.asyncio
async def test_configured_test_error_does_not_publish_provider_details(
    monkeypatch, capsys
):
    from types import SimpleNamespace

    from sandboxer.tests.integration import test_codex_native_text_turn as fixture

    async def resolve(_role):
        return SimpleNamespace(
            candidate=SimpleNamespace(
                credential="opaque-fixture-value",
                endpoint=SimpleNamespace(
                    base_url="https://example.test/v1/",
                    extra_headers={"fixture": "opaque-header"},
                ),
            ),
            read_idle=2.0,
        )

    async def unavailable(*args, **kwargs):
        raise RuntimeError(
            "opaque-fixture-value https://example.test/v1/ opaque-header fixture prompt body"
        )

    monkeypatch.setattr(fixture, "configured_route", resolve)
    monkeypatch.setattr(fixture, "_run_native_text_turn", unavailable)
    with pytest.raises(pytest.fail.Exception) as failure:
        await fixture.test_pinned_codex_text_turn_with_configured_provider(None)
    assert str(failure.value) == "Configured native smoke did not complete"
    assert capsys.readouterr() == ("", "")
