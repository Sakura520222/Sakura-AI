import asyncio
import json

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI, Request
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.api.v1 import agent_management, deps
from backend.api.v1 import runtime_catalog as routes
from backend.models.admin_action_log import AdminActionLog
from backend.models.database import ConfigRevision
from backend.models.runtime_catalog_models import RuntimeArtifact, RuntimeSelection
from backend.models.telegram_models import TelegramUser
from backend.services import runtime_catalog
from backend.services.runtime_host_registry import InstalledRuntimeArtifact
from backend.webui.deps import generate_csrf_token, get_db

BASE = "/api/v1/agent/runtime/catalog"
BACKEND = "codex_app_server"


def identity(version, digit, *, backend=BACKEND):
    return runtime_catalog.ArtifactIdentity(
        backend=backend,
        version=version,
        protocol="jsonl" if backend == BACKEND else "acp-v1",
        digest="sha256:" + digit * 64,
    )


class FakeHostRegistry:
    def __init__(self):
        self.proofs = {}
        self.routes = set()
        self.pending_routes = None
        self.offered = None

    async def list_candidates(self, backend):
        return (
            self.offered
            if self.offered is not None
            else [row for row in self.proofs if row.backend == backend]
        )

    async def verify(self, identity):
        return self.proofs.get(identity)

    async def can_route(self, identity):
        if self.pending_routes is not None:
            await self.pending_routes(identity)
        return identity in self.routes

    def allow(self, identity, *, routable=True):
        self.proofs[identity] = runtime_catalog.VerifiedArtifact(identity, "sandboxd")
        if routable:
            self.routes.add(identity)

    async def diagnostics(self, backend):
        if backend == "opencode":
            return (
                InstalledRuntimeArtifact(
                    backend=backend,
                    version="1.19.6",
                    protocol="acp-v1",
                    manifest_digest=None,
                    local_config_digest="sha256:" + "d" * 64,
                    can_probe=True,
                ),
            )
        return (
            (
                InstalledRuntimeArtifact(
                    backend="codex_app_server",
                    version="0.170.0",
                    protocol="jsonl",
                    manifest_digest=None,
                    local_config_digest="sha256:" + "e" * 64,
                ),
            )
            if backend == BACKEND
            else ()
        )

    async def probe_installed(self, backend, local_config_digest):
        for artifact in await self.diagnostics(backend):
            if (
                artifact.can_probe
                and artifact.local_config_digest == local_config_digest
            ):
                return artifact.model_copy(update={"protocol_verified": True})
        return None


@pytest_asyncio.fixture
async def catalog_api(tmp_path, monkeypatch):
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{(tmp_path / 'catalog.db').as_posix()}",
        connect_args={"autocommit": False},
    )
    async with engine.begin() as db:
        for cls in (
            TelegramUser,
            ConfigRevision,
            AdminActionLog,
            RuntimeArtifact,
            RuntimeSelection,
        ):
            await db.run_sync(cls.__table__.create)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions() as db:
        db.add(TelegramUser(id=7, github_username="fixture-admin", role="super_admin"))
        await db.commit()
    app = FastAPI()
    app.include_router(agent_management.router, prefix="/api/v1")

    async def db_dependency():
        async with sessions() as db:
            yield db

    async def authenticate(request: Request):
        return {
            "user_id": 7,
            "sub": "fixture-admin",
            "role": request.headers.get("x-role", "super_admin"),
        }

    monkeypatch.setattr(deps, "require_api_auth", authenticate)
    app.dependency_overrides[get_db] = db_dependency
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://fixture"
    ) as http:
        yield http, app, sessions, {"X-CSRF-Token": generate_csrf_token()}
    await engine.dispose()


def installed_host(app):
    host = FakeHostRegistry()
    app.dependency_overrides[routes.runtime_host_registry] = lambda: host
    return host


async def register(http, csrf, artifact, revision=0):
    result = await http.post(
        BASE + "/artifacts",
        headers=csrf,
        json={"identity": artifact.model_dump(), "expected_revision": revision},
    )
    assert result.status_code == 200, result.text
    return result.json()


async def change(http, csrf, action, revision, artifact_id=None, *, backend=BACKEND):
    body = {"action": action, "expected_revision": revision}
    if artifact_id is not None:
        body["artifact_id"] = artifact_id
    return await http.post(f"{BASE}/{backend}/selection", headers=csrf, json=body)


@pytest.mark.asyncio
async def test_default_catalog_cannot_register_or_route_and_pi_is_immutable(
    catalog_api,
):
    http, _, sessions, csrf = catalog_api
    response = await http.get(f"{BASE}/{BACKEND}")
    assert response.json() == {
        "backend": BACKEND,
        "default_backend": "pi",
        "revision": 0,
        "active_id": None,
        "previous_id": None,
        "items": [],
        "next_before": None,
        "active": None,
        "previous": None,
        "host_inventory_available": False,
        "installed_artifacts": [],
        "registration_candidates": [],
    }
    assert response.headers["cache-control"] == "no-store"
    proposal = {
        "identity": identity("0.124.0", "a").model_dump(),
        "expected_revision": 0,
    }
    for role in ("user", "admin"):
        headers = {**csrf, "X-Role": role}
        assert (await http.get(f"{BASE}/{BACKEND}", headers=headers)).status_code == 403
        assert (
            await http.post(BASE + "/artifacts", headers=headers, json=proposal)
        ).status_code == 403
    assert (await http.post(BASE + "/artifacts", json=proposal)).status_code == 422
    result = await http.post(BASE + "/artifacts", headers=csrf, json=proposal)
    assert (
        result.status_code == 503
        and result.json()["detail"] == "runtime_verifier_unavailable"
    )
    for override in (
        {"backend": "pi"},
        {"protocol": "acp-v1"},
        {"digest": "mutable:latest"},
        {"api_key": "opaque-secret-fixture"},
    ):
        invalid = await http.post(
            BASE + "/artifacts",
            headers=csrf,
            json={**proposal, "identity": {**proposal["identity"], **override}},
        )
        assert (
            invalid.status_code == 422 and "opaque-secret-fixture" not in invalid.text
        )
    assert (await change(http, csrf, "disable", 0, 1, backend="pi")).status_code == 422
    async with sessions() as db:
        assert (await db.scalars(select(RuntimeArtifact))).all() == []
        assert (await db.scalars(select(AdminActionLog))).all() == []


@pytest.mark.asyncio
async def test_registration_requires_exact_host_proof_and_does_not_imply_routability(
    catalog_api,
):
    http, app, sessions, csrf = catalog_api
    host = installed_host(app)
    requested = identity("0.124.0", "a")
    proposal = {"identity": requested.model_dump(), "expected_revision": 0}
    for different in (
        identity("0.124.1", "a"),
        identity("0.124.0", "b"),
        identity("1.19.6", "a", backend="opencode"),
    ):
        host.proofs[requested] = runtime_catalog.VerifiedArtifact(different, "sandboxd")
        result = await http.post(BASE + "/artifacts", headers=csrf, json=proposal)
        assert (
            result.status_code == 422
            and result.json()["detail"] == "runtime_artifact_unverified"
        )
    host.allow(requested, routable=False)
    registered = await register(http, csrf, requested)
    assert registered["revision"] == 1
    assert await register(http, csrf, requested) == registered
    blocked = await change(http, csrf, "activate", 1, registered["artifact_id"])
    assert (
        blocked.status_code == 409
        and blocked.json()["detail"] == "runtime_artifact_not_routable"
    )
    catalog = (await http.get(f"{BASE}/{BACKEND}")).json()
    assert not catalog["items"][0]["selectable"] and catalog["active_id"] is None
    assert catalog["installed_artifacts"] == [
        {
            "backend": BACKEND,
            "version": "0.170.0",
            "protocol": "jsonl",
            "manifest_digest": None,
            "local_config_digest": "sha256:" + "e" * 64,
            "can_probe": False,
            "protocol_verified": False,
        }
    ]
    host.routes.add(requested)
    del host.proofs[requested]
    assert not (await http.get(f"{BASE}/{BACKEND}")).json()["items"][0]["selectable"]
    async with sessions() as db:
        assert [row.action for row in await db.scalars(select(AdminActionLog))] == [
            "runtime_register"
        ]


@pytest.mark.asyncio
async def test_initialization_probe_requires_csrf_super_admin_and_exact_installed_id(
    catalog_api,
):
    http, app, sessions, csrf = catalog_api
    installed_host(app)
    endpoint = f"{BASE}/opencode/probe"
    payload = {"local_config_digest": "sha256:" + "d" * 64}
    assert (await http.post(endpoint, json=payload)).status_code == 422
    assert (
        await http.post(endpoint, headers={"X-CSRF-Token": "invalid"}, json=payload)
    ).status_code == 403
    assert (
        await http.post(endpoint, headers={**csrf, "X-Role": "admin"}, json=payload)
    ).status_code == 403
    assert (
        await http.post(
            endpoint, headers=csrf, json={**payload, "prompt": "no model access"}
        )
    ).status_code == 422
    assert (
        await http.post(
            endpoint, headers=csrf, json={"local_config_digest": "sha256:" + "c" * 64}
        )
    ).status_code == 409
    response = await http.post(endpoint, headers=csrf, json=payload)
    assert (
        response.status_code == 200 and response.headers["cache-control"] == "no-store"
    )
    assert response.json()["protocol_verified"] is True
    assert response.json()["local_config_digest"] == payload["local_config_digest"]
    assert (await http.get(f"{BASE}/opencode")).json()["active_id"] is None
    async with sessions() as db:
        assert (await db.scalars(select(RuntimeArtifact))).all() == []


@pytest.mark.asyncio
async def test_catalog_offers_only_exact_verified_routable_unregistered_releases(
    catalog_api,
):
    http, app, sessions, csrf = catalog_api
    host = installed_host(app)
    eligible = identity("0.124.0", "a")
    no_factory = identity("0.124.1", "b")
    mismatched = identity("0.124.2", "c")
    cross_backend = identity("1.19.6", "d", backend="opencode")
    host.allow(eligible)
    host.allow(no_factory, routable=False)
    host.allow(mismatched)
    host.proofs[mismatched] = runtime_catalog.VerifiedArtifact(eligible, "sandboxd")
    host.allow(cross_backend)
    host.offered = [eligible, eligible, no_factory, mismatched, cross_backend]

    view = (await http.get(f"{BASE}/{BACKEND}")).json()
    assert view["host_inventory_available"]
    assert view["registration_candidates"] == [
        {**eligible.model_dump(), "source": "sandboxd"}
    ]
    body = {
        "identity": eligible.model_dump(),
        "expected_revision": 0,
        "require_routable": True,
    }
    host.routes.remove(eligible)
    denied = await http.post(BASE + "/artifacts", headers=csrf, json=body)
    assert (
        denied.status_code == 409
        and denied.json()["detail"] == "runtime_artifact_not_routable"
    )
    async with sessions() as db:
        assert (await db.scalars(select(RuntimeArtifact))).all() == []
    host.routes.add(eligible)
    saved = await http.post(BASE + "/artifacts", headers=csrf, json=body)
    assert saved.status_code == 200, saved.text
    view = (await http.get(f"{BASE}/{BACKEND}")).json()
    assert view["registration_candidates"] == []
    assert view["items"][0]["selectable"]


@pytest.mark.asyncio
async def test_switch_disable_and_rollback_preserve_an_admitted_exact_pin(catalog_api):
    http, app, sessions, csrf = catalog_api
    host = installed_host(app)
    current, next_version = identity("0.124.0", "a"), identity("0.125.0", "b")
    for artifact in (current, next_version):
        host.allow(artifact)
    first = (await register(http, csrf, current))["artifact_id"]
    second = (await register(http, csrf, next_version, 1))["artifact_id"]
    assert (await change(http, csrf, "activate", 2, first)).json() == {"revision": 3}
    async with sessions() as db:
        pin = await runtime_catalog.pin_active_runtime(db, BACKEND, host)
        await db.commit()
    assert (pin.artifact_id, pin.identity, pin.admitted_revision) == (first, current, 3)
    pin = runtime_catalog.RuntimePin.model_validate_json(pin.model_dump_json())
    assert (await change(http, csrf, "activate", 3, second)).json() == {"revision": 4}
    assert (await change(http, csrf, "disable", 3, second)).status_code == 409
    assert (
        await change(http, csrf, "activate", 4, second, backend="opencode")
    ).status_code == 404
    host.routes.remove(current)
    assert (await change(http, csrf, "rollback", 4)).status_code == 409
    view = (await http.get(f"{BASE}/{BACKEND}")).json()
    assert view["active"]["id"] == second and view["active"]["selectable"]
    assert view["previous"]["id"] == first and not view["previous"]["selectable"]
    paged = (await http.get(f"{BASE}/{BACKEND}?before={first}")).json()
    assert paged["items"] == [] and paged["active"] == view["active"]
    assert paged["previous"] == view["previous"]
    host.routes.add(current)
    assert (await change(http, csrf, "rollback", 4)).json() == {"revision": 5}
    assert (await change(http, csrf, "disable", 5, first)).json() == {"revision": 6}
    view = (await http.get(f"{BASE}/{BACKEND}")).json()
    assert (view["active_id"], view["previous_id"], view["default_backend"]) == (
        None,
        second,
        "pi",
    )
    assert (
        next(row for row in view["items"] if row["id"] == first)["state"] == "disabled"
    )
    assert (await register(http, csrf, current, 6))["revision"] == 6
    async with sessions() as db:
        assert await runtime_catalog.resolve_pinned_runtime(db, pin, host) == current
        with pytest.raises(runtime_catalog.CatalogError, match="runtime_pin_mismatch"):
            await runtime_catalog.resolve_pinned_runtime(
                db, pin.model_copy(update={"identity": next_version}), host
            )
        with pytest.raises(
            runtime_catalog.CatalogError, match="runtime_selection_unavailable"
        ):
            await runtime_catalog.pin_active_runtime(db, BACKEND, host)
    assert (await change(http, csrf, "rollback", 6)).json() == {"revision": 7}
    async with sessions() as db:
        next_pin = await runtime_catalog.pin_active_runtime(db, BACKEND, host)
        assert next_pin.identity == next_version
        assert await runtime_catalog.resolve_pinned_runtime(db, pin, host) == current
        assert (await db.get(RuntimeArtifact, first)).digest == current.digest
        rows = (
            await db.scalars(select(AdminActionLog).order_by(AdminActionLog.id))
        ).all()
        assert [row.action for row in rows] == [
            "runtime_register",
            "runtime_register",
            "runtime_activate",
            "runtime_activate",
            "runtime_rollback",
            "runtime_disable",
            "runtime_rollback",
        ]
        assert [json.loads(row.detail)["revision"] for row in rows] == list(range(1, 8))


@pytest.mark.asyncio
async def test_reselecting_the_prior_artifact_after_disable_creates_no_self_rollback(
    catalog_api,
):
    http, app, _, csrf = catalog_api
    host = installed_host(app)
    items = []
    for revision, artifact in enumerate(
        (identity("0.124.0", "a"), identity("0.125.0", "b"))
    ):
        host.allow(artifact)
        items.append((await register(http, csrf, artifact, revision))["artifact_id"])
    first, second = items
    assert (await change(http, csrf, "activate", 2, first)).status_code == 200
    assert (await change(http, csrf, "activate", 3, second)).status_code == 200
    assert (await change(http, csrf, "disable", 4, second)).status_code == 200
    assert (await change(http, csrf, "activate", 5, first)).status_code == 200
    page = (await http.get(f"{BASE}/{BACKEND}")).json()
    assert (page["active_id"], page["previous_id"]) == (first, None)
    assert (await change(http, csrf, "rollback", 6)).status_code == 409


@pytest.mark.asyncio
async def test_a_disabled_version_requires_explicit_reactivation_and_fresh_host_proof(
    catalog_api,
):
    http, app, _, csrf = catalog_api
    host = installed_host(app)
    current = identity("1.19.6", "a", backend="opencode")
    host.allow(current)
    row = await register(http, csrf, current)
    version = row["artifact_id"]
    enabled = await change(http, csrf, "activate", 1, version, backend="opencode")
    assert enabled.json() == {"revision": 2}
    disabled = await change(http, csrf, "disable", 2, version, backend="opencode")
    assert disabled.json() == {"revision": 3}
    page = (await http.get(BASE + "/opencode", headers=csrf)).json()
    assert page["active"] is None and page["items"][0]["can_activate"]
    assert not page["items"][0]["selectable"]
    host.routes.clear()
    assert (
        await change(http, csrf, "activate", 3, version, backend="opencode")
    ).status_code == 409
    host.allow(current)
    assert (
        await change(http, csrf, "activate", 3, version, backend="opencode")
    ).json() == {"revision": 4}


@pytest.mark.asyncio
async def test_concurrent_activations_with_same_cas_have_one_winner(catalog_api):
    http, app, sessions, csrf = catalog_api
    host = installed_host(app)
    rows = []
    for revision, artifact in enumerate(
        (identity("0.124.0", "a"), identity("0.125.0", "b"))
    ):
        host.allow(artifact)
        rows.append((await register(http, csrf, artifact, revision))["artifact_id"])
    ready = asyncio.Event()
    count = 0

    async def available(_identity):
        nonlocal count
        count += 1
        if count == len(rows):
            ready.set()
        await asyncio.wait_for(ready.wait(), timeout=3)

    host.pending_routes = available
    first, second = await asyncio.gather(
        *(change(http, csrf, "activate", 2, row) for row in rows)
    )
    assert sorted((first.status_code, second.status_code)) == [200, 409]
    loser = first if first.status_code == 409 else second
    assert loser.json()["detail"] == "runtime_catalog_conflict"
    async with sessions() as db:
        selected = await db.get(RuntimeSelection, BACKEND)
        assert selected.active_id == rows[0 if first.status_code == 200 else 1]
        assert [
            row.action
            for row in await db.scalars(
                select(AdminActionLog).order_by(AdminActionLog.id)
            )
        ].count("runtime_activate") == 1


@pytest.mark.asyncio
async def test_disabling_during_host_verification_fences_late_activation(catalog_api):
    http, app, _, csrf = catalog_api
    host = installed_host(app)
    proposed = identity("0.124.0", "a")
    host.allow(proposed)
    artifact_id = (await register(http, csrf, proposed))["artifact_id"]
    entered = asyncio.Event()
    release = asyncio.Event()

    async def probe(_identity):
        entered.set()
        await release.wait()

    host.pending_routes = probe
    late = asyncio.create_task(change(http, csrf, "activate", 1, artifact_id))
    try:
        await asyncio.wait_for(entered.wait(), timeout=3)
        assert (await change(http, csrf, "disable", 1, artifact_id)).json() == {
            "revision": 2
        }
    finally:
        release.set()
        outcome = await asyncio.wait_for(late, timeout=3)
    assert (
        outcome.status_code == 409
        and outcome.json()["detail"] == "runtime_catalog_conflict"
    )
    page = (await http.get(f"{BASE}/{BACKEND}")).json()
    assert page["active_id"] is None and page["items"][0]["state"] == "disabled"


@pytest.mark.asyncio
async def test_audit_write_failure_rolls_back_artifact_and_revision(catalog_api):
    _, _, sessions, _ = catalog_api
    host = FakeHostRegistry()
    artifact = identity("0.124.0", "a")
    host.allow(artifact)
    async with sessions() as db:
        await db.execute(
            text(
                "CREATE TRIGGER reject_runtime_audit BEFORE INSERT ON admin_action_logs BEGIN SELECT RAISE(ABORT, 'fixture audit failure'); END"
            )
        )
        await db.commit()
        with pytest.raises(IntegrityError, match="fixture audit failure"):
            await runtime_catalog.register_artifact(
                db, artifact, actor=7, expected_revision=0, registry=host
            )
        await db.commit()
        assert (await db.scalars(select(RuntimeArtifact))).all() == []
        assert (await db.scalars(select(ConfigRevision))).all() == []
