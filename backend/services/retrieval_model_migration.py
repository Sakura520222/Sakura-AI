"""One-way migration from legacy retrieval settings into the model catalog."""

import json
from urllib.parse import urlsplit, urlunsplit

from loguru import logger
from sqlalchemy import or_, select

from backend.core.ai_protocol import account_store
from backend.core.ai_protocol.endpoint_security import (
    valid_rerank_path,
    validate_provider_base_url,
)
from backend.core.ai_protocol.models import ProtocolFamily
from backend.core.ai_protocol.registry import (
    ensure_trailing_slash,
    resolve_account_endpoint,
)
from backend.core.ai_protocol.role_config import (
    AUXILIARY_ROLES,
    ROLE_RERANK,
    _parse_protocol_family,
)
from backend.core.ai_providers import get_builtin_provider
from backend.core.config import Settings, get_settings
from backend.core.time_service import now_utc
from backend.models.database import AppConfig
from backend.services.billing_pricing import validate_price_config
from backend.services.billing_service import BillingService
from backend.services.config_store import lock_config

LEGACY_RETRIEVAL_KEYS = frozenset(
    {
        f"{role}_{field}"
        for role in AUXILIARY_ROLES
        for field in ("provider", "base_url", "api_key", "model")
    }
    | {"embedding_dimension"}
)
_MIGRATION_KEY = "migration.retrieval_model_catalog_v1"
_ACCOUNT_PREFIX = "ai_account."
_BINDING_KEY = "ai_role_bindings"
_KEY_FIELDS = (
    "star_aid_token_encryption_key",
    "two_factor_encryption_key",
    "webui_secret_key",
)


async def migrate_retrieval_model_config(
    db, *, legacy_input: dict | None = None
) -> dict:
    """Migrate one settings snapshot under the config lock; caller commits."""
    await lock_config(db, "validation/global")
    rows = (
        await db.scalars(
            select(AppConfig)
            .where(
                or_(
                    AppConfig.key_name.in_(
                        LEGACY_RETRIEVAL_KEYS
                        | {_MIGRATION_KEY, _BINDING_KEY, *_KEY_FIELDS}
                    ),
                    AppConfig.key_name.startswith(_ACCOUNT_PREFIX),
                    AppConfig.key_name.startswith("ai_model_override."),
                )
            )
            .with_for_update()
        )
    ).all()
    values = {row.key_name: row for row in rows}
    if _MIGRATION_KEY in values and legacy_input is None:
        return {}

    settings = get_settings()

    def setting(key: str) -> str:
        if legacy_input is not None and key in LEGACY_RETRIEVAL_KEYS:
            return str(legacy_input.get(key, Settings.model_fields[key].default) or "")
        row = values.get(key)
        return (
            str(row.key_value or "")
            if row is not None
            else str(getattr(settings, key, "") or "")
        )

    async def write(key: str, payload: dict) -> None:
        row = values.get(key)
        if row is None:
            row = AppConfig(key_name=key)
            values[key] = row
            db.add(row)
        row.key_value = json.dumps(payload, ensure_ascii=False)
        revision = await lock_config(db, f"app/{key}")
        revision.revision += 1

    def read_object(key: str) -> dict:
        row = values.get(key)
        data = (
            account_store._safe_json_loads(row.key_value) if row is not None else None
        )
        return data if isinstance(data, dict) else {}

    key_material = next((value for key in _KEY_FIELDS if (value := setting(key))), None)
    accounts = [
        account_store._account_from_dict(read_object(key))
        for key in values
        if key.startswith(_ACCOUNT_PREFIX)
    ]
    bindings = read_object(_BINDING_KEY)
    billing = BillingService(db)
    audit = read_object(_MIGRATION_KEY)
    updates = {}
    for role in AUXILIARY_ROLES:
        if legacy_input is not None and not any(
            key.startswith(f"{role}_") for key in legacy_input
        ):
            continue
        if role in bindings:
            updates[role] = {"state": "using_catalog"}
            continue
        provider_id = setting(f"{role}_provider").strip().lower()
        credential = setting(f"{role}_api_key").strip()
        model_id = setting(f"{role}_model").strip()
        # Respect the providers supported by the old runtime and its explicit disable.
        supported = (
            {"siliconflow"}
            if role == ROLE_RERANK
            else {"siliconflow", "openai", "ollama"}
        )
        if provider_id not in supported or not credential and provider_id != "ollama":
            updates[role] = {"state": "unconfigured"}
            continue
        base = setting(f"{role}_base_url").strip()
        if not model_id or not base:
            updates[role] = {"state": "invalid_legacy_route"}
            continue
        if role == ROLE_RERANK:
            if not validate_provider_base_url("custom", base)[0]:
                updates[role] = {"state": "invalid_legacy_route"}
                continue
            split = urlsplit(base)
            directory, _, path = split.path.rstrip("/").rpartition("/")
            base = urlunsplit(split._replace(path=directory or "/"))
            if not valid_rerank_path(path):
                updates[role] = {"state": "invalid_legacy_route"}
                continue
        # Older deployments could point a named provider to their own relay.
        # Keep that endpoint as a custom account rather than bypassing admission.
        provider = (
            provider_id
            if validate_provider_base_url(provider_id, base)[0]
            else "custom"
        )
        override_key = f"ai_model_override.{provider}.{model_id}"
        if not validate_provider_base_url(provider, base)[0] or len(override_key) > 100:
            updates[role] = {"state": "invalid_legacy_route"}
            continue

        family = ProtocolFamily.OPENAI_COMPATIBLE
        endpoint = ensure_trailing_slash(base)
        account = next(
            (
                item
                for item in accounts
                if (
                    item.enabled
                    and item.id
                    and not item.credential_unavailable
                    and item.provider_id == provider
                    and _parse_protocol_family(item.protocol)
                    in (family, ProtocolFamily.OPENAI_RESPONSES)
                    and item.api_key == credential
                    and resolve_account_endpoint(
                        get_builtin_provider(provider),
                        family=_parse_protocol_family(item.protocol),
                        base_url=item.api_base,
                    ).base_url
                    == endpoint
                )
            ),
            None,
        )
        new_catalog_model = account is None or model_id not in account.models
        if account is None:
            now = now_utc().timestamp()
            account = account_store.ProviderAccount(
                id=account_store.generate_account_id(),
                name=f"{get_builtin_provider(provider).label} ({role})",
                provider_id=provider,
                protocol=family.value,
                api_base=base,
                api_key=credential,
                models=[model_id],
                default_model=model_id,
                created_at=now,
                updated_at=now,
            )
            accounts.append(account)
        elif model_id not in account.models:
            account.models.append(model_id)
            account.updated_at = now_utc().timestamp()
        protected = account_store.protect_account_config(
            json.dumps(account.to_dict(), ensure_ascii=False), key_material=key_material
        )
        await write(f"{_ACCOUNT_PREFIX}{account.id}", json.loads(protected))

        legacy_price = await billing._price(provider_id, model_id, role)
        if legacy_price:
            try:
                validate_price_config(legacy_price.config)
            except ValueError, ArithmeticError:
                legacy_price = None
        override = read_object(override_key)
        capabilities = override.setdefault("capabilities", {})
        capabilities.setdefault(
            "token_usage",
            legacy_price is not None or provider_id in {"openai", "siliconflow"},
        )
        capabilities[role] = True
        # Reuse existing chat models with unrelated names or explicitly enabled capabilities.
        if new_catalog_model:
            capabilities.setdefault("chat", False)
            capabilities.setdefault("tools", False)
            capabilities.setdefault("streaming", False)
            capabilities.setdefault("stream_usage", False)
        if role == ROLE_RERANK:
            override.setdefault("rerank_path", path)
        await write(override_key, override)

        bindings[role] = {
            "primary": {"account": account.id, "model": model_id},
            "fallback": [],
        }
        updates[role] = {
            "state": "migrated",
            "account_id": account.id,
            "model_id": model_id,
        }
        if (
            legacy_price is not None
            and await billing._price(provider, model_id, role, account_id=account.id)
            is None
        ):
            price = await billing.publish_price(
                provider,
                model_id,
                role,
                legacy_price.config,
                actor_id=legacy_price.actor_id,
                account_id=account.id,
            )
            updates[role].update(
                legacy_price_profile_id=legacy_price.id,
                account_price_profile_id=price.id,
            )

    if any(item["state"] == "migrated" for item in updates.values()):
        await write(_BINDING_KEY, bindings)
    for key in LEGACY_RETRIEVAL_KEYS:
        row = values.get(key)
        role = key.split("_", 1)[0]
        if (
            row is not None
            and updates.get(role, {}).get("state") != "invalid_legacy_route"
        ):
            await db.delete(row)
            revision = await lock_config(db, f"app/{key}")
            revision.revision += 1
    audit.update(
        {
            role: result
            for role, result in updates.items()
            if role not in audit or result["state"] == "migrated"
        }
    )
    await write(_MIGRATION_KEY, audit)
    logger.info(
        "Retrieval model migration staged: {}",
        {role: item["state"] for role, item in updates.items()},
    )
    return updates
