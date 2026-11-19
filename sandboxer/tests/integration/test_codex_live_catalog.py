"""Offline checks for the configured native smoke's reader and dispatch fence."""

from __future__ import annotations

import json
from dataclasses import replace

import httpx
import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from backend.core import bootstrap
from backend.core.ai_protocol.models import ProtocolFamily
from backend.models import database
from backend.models.database import AppConfig, ConfigRevision
from sandboxer.tests.integration.codex_live_catalog import (
    NativeFixtureError,
    configured_route,
    project_compatible_responses,
    responses_projection_enabled,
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

    async def resolve(_role, *, allow_compatible_projection=False):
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

    calls = []

    async def unavailable(*args, **kwargs):
        calls.append(True)
        raise RuntimeError(
            "opaque-fixture-value https://example.test/v1/ opaque-header fixture prompt body"
        )

    monkeypatch.delenv("SAKURA_CODEX_TEXT_PROJECT_RESPONSES", raising=False)
    monkeypatch.setattr(fixture, "configured_route", resolve)
    monkeypatch.setattr(fixture, "_run_native_text_turn", unavailable)
    with pytest.raises(pytest.fail.Exception) as failure:
        await fixture.test_pinned_codex_text_turn_with_configured_provider(None)
    assert str(failure.value) == "Configured native smoke did not complete"
    captured = capsys.readouterr()
    output = json.loads(captured.out)["native_diagnostics"]
    assert calls == [True] and captured.err == ""
    assert output["counts"] == {}
    assert all(
        value not in captured.out
        for value in (
            "opaque-fixture-value",
            "example.test",
            "opaque-header",
            "fixture prompt",
        )
    )


@pytest.mark.asyncio
async def test_compatible_catalog_requires_opt_in_and_preserves_encrypted_account(
    catalog,
):
    with Session(catalog) as db:
        row = db.scalars(
            select(AppConfig).where(AppConfig.key_name == "ai_account.fixture")
        ).one()
        content = json.loads(row.key_value)
        content["protocol"] = "openai-compatible"
        content["api_base"] = "https://gateway.example.test:8443/scoped/v1/"
        original = row.key_value = json.dumps(content)
        db.commit()

    with pytest.raises(NativeFixtureError, match="metered Responses"):
        await configured_route("agent_team")
    route = await configured_route("agent_team", allow_compatible_projection=True)
    assert route.compatible_projection
    assert route.candidate.account_id == "fixture"
    assert route.candidate.model.model_id == "gpt-5.5"
    assert route.candidate.credential == "synthetic-only"
    assert route.candidate.effective_protocol is ProtocolFamily.OPENAI_RESPONSES
    assert (
        route.candidate.endpoint.base_url
        == "https://gateway.example.test:8443/scoped/v1/"
    )
    assert route.candidate.endpoint.chat_path == "responses"
    with Session(catalog) as db:
        assert (
            db.scalars(
                select(AppConfig.key_value).where(
                    AppConfig.key_name == "ai_account.fixture"
                )
            ).one()
            == original
        )


@pytest.mark.parametrize("value", ["true", "yes", "2", " 1 "])
def test_fixture_option_requires_literal_opt_in(value):
    with pytest.raises(NativeFixtureError, match="0 or 1"):
        responses_projection_enabled(value)
    assert responses_projection_enabled("1")
    assert not responses_projection_enabled("") and not responses_projection_enabled(
        "0"
    )


@pytest.fixture
def compatible():
    from tests.test_unified_client_fallback import _candidate

    base = _candidate(
        ProtocolFamily.OPENAI_COMPATIBLE,
        "gpt-5.5",
        account_id="fixture",
        credential="opaque-synthetic",
    )
    declaration = replace(base.provider, id="custom")
    endpoint = replace(
        base.endpoint, base_url="https://gateway.example.test:8443/scoped/v1/"
    )
    return replace(base, provider=declaration, endpoint=endpoint)


def test_projection_retains_everything_except_the_protocol_and_operation(compatible):
    projected = project_compatible_responses(compatible)
    assert projected == replace(
        compatible,
        protocol=ProtocolFamily.OPENAI_RESPONSES,
        endpoint=replace(compatible.endpoint, chat_path="responses"),
    )
    assert (
        projected.model is compatible.model
        and projected.provider is compatible.provider
    )
    assert compatible.effective_protocol is ProtocolFamily.OPENAI_COMPATIBLE
    assert compatible.endpoint.chat_path == "chat/completions"


@pytest.mark.parametrize(
    "base",
    [
        "http://gateway.example.test/v1/",
        "https://fake:fake@gateway.example.test/v1/",
        "https://gateway.example.test/v1/?fixture=1",
        "https://gateway.example.test/v1/#fixture",
        "https://gateway.example.test:0/v1/",
    ],
)
def test_projection_rejects_unsafe_source_even_if_resolved(compatible, base):
    candidate = replace(
        compatible, endpoint=replace(compatible.endpoint, base_url=base)
    )
    with pytest.raises(NativeFixtureError, match="safe HTTPS endpoint"):
        project_compatible_responses(candidate)


@pytest.mark.parametrize(
    "base",
    [
        "https://other.example.test:8443/scoped/v1/",
        "https://gateway.example.test:8444/scoped/v1/",
        "https://gateway.example.test:8443/another/v1/",
    ],
)
def test_projection_rejects_resolver_changing_origin_or_base_path(
    compatible, monkeypatch, base
):
    from sandboxer.tests.integration import codex_live_catalog as catalog_module

    monkeypatch.setattr(
        catalog_module,
        "resolve_account_endpoint",
        lambda *args, **kwargs: replace(
            compatible.endpoint, base_url=base, chat_path="responses"
        ),
    )
    with pytest.raises(NativeFixtureError, match="would change"):
        project_compatible_responses(compatible)


def test_projection_rejects_noncompatible_scope_or_routing_headers(compatible):
    for candidate in (
        replace(compatible, protocol=ProtocolFamily.ANTHROPIC_NATIVE),
        replace(compatible, endpoint=replace(compatible.endpoint, chat_path="other")),
        replace(
            compatible,
            endpoint=replace(
                compatible.endpoint, extra_headers={"Host": "other.example.test"}
            ),
        ),
    ):
        with pytest.raises(NativeFixtureError, match="resolved compatible account"):
            project_compatible_responses(candidate)
