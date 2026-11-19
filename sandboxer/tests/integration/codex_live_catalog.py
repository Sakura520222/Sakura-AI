"""Read one existing configured model role for the opt-in Codex smoke."""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from pathlib import Path
from urllib.parse import urlsplit

from sqlalchemy import make_url, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
from sqlalchemy.sql import Select

from backend.core.ai_protocol.endpoint_security import validate_provider_base_url
from backend.core.ai_protocol.models import AuthScheme, ProtocolFamily, ResolvedModel
from backend.core.ai_protocol.registry import resolve_account_endpoint

_EFFECTIVE_FIELDS = (
    "star_aid_token_encryption_key",
    "two_factor_encryption_key",
    "webui_secret_key",
    "ai_api_timeout_seconds",
)


@dataclass(frozen=True, slots=True, repr=False)
class ConfiguredRoute:
    candidate: ResolvedModel
    read_idle: float
    compatible_projection: bool = False


class NativeFixtureError(RuntimeError):
    """A controlled fixture failure. Do not include provider or request values."""


class ReadOnlyConfigSession(AsyncSession):
    async def execute(self, statement, *args, **kwargs):
        if not isinstance(statement, Select):
            raise NativeFixtureError("The configured catalog only permits reads")
        return await super().execute(statement, *args, **kwargs)


def responses_projection_enabled(value: str) -> bool:
    if value not in {"", "0", "1"}:
        raise NativeFixtureError("The fixture projection option must be 0 or 1")
    return value == "1"


def _https_origin(base_url: str) -> tuple[str, int]:
    try:
        parsed = urlsplit(base_url)
        port = parsed.port
    except ValueError:
        raise NativeFixtureError(
            "Fixture projection requires a safe HTTPS endpoint"
        ) from None
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or port == 0
        or any(character.isspace() for character in base_url)
        or any(character in base_url for character in ("?", "#", "\\"))
    ):
        raise NativeFixtureError("Fixture projection requires a safe HTTPS endpoint")
    return parsed.hostname, 443 if port is None else port


def project_compatible_responses(candidate: ResolvedModel) -> ResolvedModel:
    """Keep the same account and base path; change only the Responses operation."""
    original = candidate.endpoint
    if (
        candidate.effective_protocol is not ProtocolFamily.OPENAI_COMPATIBLE
        or not candidate.account_id
        or not candidate.credential
        or original.chat_path != "chat/completions"
        or original.auth_scheme is not AuthScheme.BEARER
        or original.extra_headers
    ):
        raise NativeFixtureError(
            "Fixture projection requires a resolved compatible account"
        )
    origin = _https_origin(original.base_url)
    target = resolve_account_endpoint(
        candidate.provider,
        family=ProtocolFamily.OPENAI_RESPONSES,
        base_url=original.base_url,
    )
    if (
        _https_origin(target.base_url) != origin
        or target.base_url != original.base_url
        or target.chat_path != "responses"
        or target.auth_scheme is not original.auth_scheme
        or target.extra_headers
        or not validate_provider_base_url(
            candidate.provider.id,
            target.base_url,
            protocol=ProtocolFamily.OPENAI_RESPONSES,
        )[0]
    ):
        raise NativeFixtureError(
            "Fixture projection would change the approved endpoint"
        )
    return replace(candidate, protocol=ProtocolFamily.OPENAI_RESPONSES, endpoint=target)


async def configured_route(
    role: str,
    *,
    allow_compatible_projection: bool = False,
) -> ConfiguredRoute:
    """Resolve within the App process, before starting the isolated native lane."""
    from backend.core.ai_protocol.role_config import (
        CHAT_ROLES,
        resolve_role_from_config,
    )
    from backend.core.bootstrap import read_connection_config
    from backend.core.config import get_settings, update_settings_field
    from backend.core.log_sanitizer import sensitive_log_scope
    from backend.models import database

    if type(allow_compatible_projection) is not bool:
        raise NativeFixtureError("The fixture projection must be explicitly enabled")
    if role not in CHAT_ROLES:
        raise NativeFixtureError("Select a configured chat role for the native smoke")
    settings = get_settings()
    url = read_connection_config().get("database_url") or settings.database_url
    if not isinstance(url, str) or not url:
        raise NativeFixtureError("Configured catalog connection is unavailable")

    readonly = {
        "mysql": "SET SESSION TRANSACTION READ ONLY",
        "postgresql": "SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY",
        "sqlite": "PRAGMA query_only=ON",
    }
    saved_factory = database.async_session
    engine = None
    with sensitive_log_scope(url):
        try:
            target = make_url(database.normalize_database_url(url))
            dialect = target.get_backend_name()
            if dialect not in readonly or (
                dialect == "sqlite"
                and (not target.database or not Path(target.database).is_file())
            ):
                raise NativeFixtureError("Configured catalog dialect is unavailable")
            engine = create_async_engine(
                target, poolclass=NullPool, hide_parameters=True
            )
            async with engine.connect() as connection:
                # Session-level only, no persistent catalog or schema writes.
                await connection.exec_driver_sql(readonly[dialect])
                await connection.commit()
                database.async_session = async_sessionmaker(
                    connection, class_=ReadOnlyConfigSession, autoflush=False
                )
                try:
                    async with database.async_session() as catalog:
                        rows = await catalog.execute(
                            select(
                                database.AppConfig.key_name,
                                database.AppConfig.key_value,
                            ).where(database.AppConfig.key_name.in_(_EFFECTIVE_FIELDS))
                        )
                        effective = dict(rows.all())
                    defaults = {
                        key: getattr(settings, key) for key in _EFFECTIVE_FIELDS
                    }
                    with sensitive_log_scope(*effective.values()):
                        try:
                            for key, value in effective.items():
                                if value is not None:
                                    update_settings_field(key, value)
                            chain = await resolve_role_from_config(role)
                            read_idle = settings.ai_api_timeout_seconds
                        finally:
                            for key, value in defaults.items():
                                setattr(settings, key, value)
                finally:
                    database.async_session = saved_factory
            candidate = chain.primary if chain is not None else None
            projected = False
            if (
                allow_compatible_projection
                and candidate is not None
                and candidate.effective_protocol is ProtocolFamily.OPENAI_COMPATIBLE
            ):
                candidate = project_compatible_responses(candidate)
                projected = True
            if (
                candidate is None
                or candidate.effective_protocol is not ProtocolFamily.OPENAI_RESPONSES
                or not candidate.account_id
                or not candidate.credential
                or not candidate.model.capabilities.streaming
                or not candidate.model.capabilities.token_usage
                or not math.isfinite(read_idle)
                or read_idle <= 0
            ):
                raise NativeFixtureError(
                    "Resolved role must have a metered Responses account"
                )
            return ConfiguredRoute(candidate, read_idle, projected)
        except NativeFixtureError:
            raise
        except Exception:
            raise NativeFixtureError(
                "Configured catalog could not be resolved"
            ) from None
        finally:
            if engine is not None:
                await engine.dispose()
