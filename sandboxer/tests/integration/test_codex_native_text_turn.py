"""Opt-in Linux smoke against the pinned scratch Codex runner and synthetic SSE."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import sys
import tempfile
from contextlib import AsyncExitStack
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from sandboxer.tests.integration import (
    test_codex_native_dynamic_tool_contract as tool_fixture,
)
from sandboxer.tests.integration.codex_fixture_diagnostics import (
    NativeFixtureDiagnostics,
)
from sandboxer.tests.integration.codex_live_catalog import (
    NativeFixtureError,
    configured_route,
    responses_projection_enabled,
)

_MODEL = "gpt-5.5"
_MARKER = "SAKURA_NATIVE_FIXTURE_OK"
_IMAGE = os.getenv("SAKURA_CODEX_TEXT_FIXTURE_IMAGE")
_ENROLLED_IMAGE = os.getenv("SAKURA_CODEX_ENROLLED_FIXTURE_IMAGE")
_LIVE_ROLE = os.getenv("SAKURA_CODEX_TEXT_LIVE_ROLE", "").strip()
_LIVE_READ_TOOL = os.getenv("SAKURA_CODEX_LIVE_READ_TOOL") == "1"
_ROOT = Path(__file__).resolve().parents[3]
_BASE = "/v1/runtime-sessions"

from tests.test_billing_usage_attribution import sql_runtime as runtime_fixture

sql_runtime = runtime_fixture


def _upstream_frames(model_id):
    part = {"type": "output_text", "text": _MARKER, "annotations": [], "logprobs": []}
    message = {
        "type": "message",
        "id": "msg_fixture",
        "role": "assistant",
        "status": "completed",
        "content": [part],
    }
    response = {
        "id": "resp_fixture",
        "object": "response",
        "created_at": 0,
        "status": "in_progress",
        "model": model_id,
        "output": [],
    }
    coordinate = {"item_id": "msg_fixture", "output_index": 0, "content_index": 0}
    events = [
        {"type": "response.created", "response": response},
        {
            "type": "response.output_item.added",
            "output_index": 0,
            "item": {**message, "status": "in_progress", "content": []},
        },
        {
            "type": "response.content_part.added",
            **coordinate,
            "part": {**part, "text": ""},
        },
        {
            "type": "response.output_text.delta",
            **coordinate,
            "delta": _MARKER,
            "logprobs": [],
        },
        {
            "type": "response.output_text.done",
            **coordinate,
            "text": _MARKER,
            "logprobs": [],
        },
        {"type": "response.content_part.done", **coordinate, "part": part},
        {"type": "response.output_item.done", "output_index": 0, "item": message},
        {
            "type": "response.completed",
            "response": {
                **response,
                "status": "completed",
                "output": [message],
                "usage": {
                    "input_tokens": 17,
                    "output_tokens": 5,
                    "total_tokens": 22,
                    "input_tokens_details": {"cached_tokens": 0},
                    "output_tokens_details": {"reasoning_tokens": 0},
                },
            },
        },
    ]
    for sequence, event in enumerate(events):
        yield (
            b"data: "
            + json.dumps({**event, "sequence_number": sequence}).encode()
            + b"\n\n"
        )


class SyntheticSSE(httpx.AsyncByteStream):
    def __init__(self, model_id, *, tool_leg=None):
        self.model_id = model_id
        self.tool_leg = tool_leg

    async def __aiter__(self):
        if self.tool_leg is None:
            for frame in _upstream_frames(self.model_id):
                yield frame
            return
        for event in tool_fixture._response_events(self.tool_leg):
            if self.tool_leg == 2 and event["type"] == "response.completed":
                usage = event["response"]["usage"]
                usage.update(input_tokens=23, output_tokens=7, total_tokens=30)
            yield b"data: " + json.dumps(event).encode() + b"\n\n"


class Wire:
    def __init__(self, control, session, client, diagnostics):
        self.control, self.session, self.client = control, session, client
        self.diagnostics = diagnostics
        self.path = f"{_BASE}/{session.request_id}"
        self.headers = {"x-sakura-session-token": session.session_token}
        self.written = self.read = 0
        self.methods = []
        self.events = []

    async def send_line(self, data):
        frame = json.loads(data)
        method = frame.get("method")
        assert method in {"initialize", "initialized", "thread/start", "turn/start"}
        self.methods.append(method)
        self.diagnostics.rpc(method)
        response = await self.client.post(
            f"{self.path}/stdin/{self.written}", content=data, headers=self.headers
        )
        assert response.status_code == 200, response.json().get("error")
        self.written += 1

    async def receive_line(self, maximum_bytes):
        while True:
            response = await self.client.get(
                f"{self.path}/stdout/{self.read}", headers=self.headers
            )
            if response.status_code != 200:
                raise NativeFixtureError("Native control read failed")
            data = response.json()["data"]
            if data["state"] == "pending":
                continue
            assert data["state"] == "ready"
            self.read += 1
            line = data["line"].encode()
            assert len(line) <= maximum_bytes
            frame = json.loads(line)
            method = frame.get("method")
            if frame.get("id") == 1 and "result" in frame:
                assert "0.170.0" in frame["result"]["userAgent"]
                assert frame["result"]["platformOs"] == "linux"
            self.diagnostics.rpc(method)
            if method == "turn/completed":
                self.events.append(method)
            if "id" in frame and method is not None:
                self.diagnostics.bump("approval_notice")
            if method == "error" or "error" in frame:
                params = frame.get("params")
                details = params.get("error") if isinstance(params, dict) else None
                self.diagnostics.record_error(frame.get("error", details))
                raise NativeFixtureError("Native App Server reported a turn error")
            return line

    async def aclose(self):
        await self.control.close(self.session)


def _install_provider_socket_probe(path: Path) -> None:
    # This fixture process owns the socket and runs a single native session.
    # The production socket has no diagnostic output or alternate admission.
    from sakura_ai_sandboxer import provider_socket
    from sakura_ai_sandboxer.errors import InvalidRequestError

    diagnostics = NativeFixtureDiagnostics()
    original_read = provider_socket.ProviderSocket._read_request
    original_normalize = provider_socket.normalize_provider_request

    def normalize(body, model_id):
        diagnostics.bump("native_json_seen")
        diagnostics.record_body(body, model_id)
        try:
            result = original_normalize(body, model_id)
        except InvalidRequestError:
            diagnostics.bump("native_json_rejected")
            raise
        diagnostics.bump("native_json_admitted")
        return result

    async def read(relay, reader):
        diagnostics.bump("provider_socket_read")
        try:
            return await original_read(relay, reader)
        except InvalidRequestError as exc:
            diagnostics.reject_socket(detail=exc.detail)
            raise
        except TimeoutError:
            diagnostics.reject_socket(idle=True)
            raise
        finally:
            diagnostics.save_socket_snapshot(path)

    provider_socket.normalize_provider_request = normalize
    provider_socket.ProviderSocket._read_request = read


async def _serve_daemon(root, instance, image):
    model_id = os.environ.get("SAKURA_CODEX_FIXTURE_MODEL", _MODEL)
    import uvicorn
    from sakura_ai_sandboxer.app import create_app
    from sakura_ai_sandboxer.config import SandboxdConfig
    from sakura_ai_sandboxer.docker_runtime import DockerRuntimeAdapter
    from sakura_ai_sandboxer.provider_registration_ipc import UnixProviderAuthorizer
    from sakura_ai_sandboxer.server import (
        _bind_secure_socket,
        create_deployment_app,
        validate_socket_filesystem,
    )

    enrolled = os.environ.get("SAKURA_CODEX_DEPLOYMENT_FIXTURE") == "1"
    _install_provider_socket_probe(root / "daemon" / "probe.json")
    config = SandboxdConfig(
        socket_path=str(root / "daemon" / "control.sock"),
        socket_owner=0,
        socket_group=9473,
        workspace_root=str(root / "workspace"),
        runtime_name="docker",
        runner_image_digest="sha256:" + "d" * 64 if enrolled else image,
        instance_id=instance,
        egress_network="none",
        cleanup_margin_seconds=10,
    )
    if enrolled:
        app = create_deployment_app(config)
    else:
        app = create_app(
            config,
            runtime=DockerRuntimeAdapter(config, enable_managed_backend=True),
            managed_models=frozenset({model_id}),
            authorize_provider_registration=UnixProviderAuthorizer(
                root / "authority",
                app_uid=0,
                app_gid=os.getegid(),
            ),
        )
    _, path = validate_socket_filesystem(config)
    listener = _bind_secure_socket(config, path)
    try:
        server = uvicorn.Server(
            uvicorn.Config(
                app,
                log_level="error",
                access_log=False,
                timeout_graceful_shutdown=10,
            )
        )
        await server.serve(sockets=[listener])
    finally:
        listener.close()
        path.unlink(missing_ok=True)


async def _wait_ready(client, daemon):
    async with asyncio.timeout(12):
        while True:
            if daemon.returncode is not None:
                pytest.fail((await daemon.stderr.read(4096)).decode(errors="replace"))
            try:
                if (await client.get("/v1/health")).status_code == 200:
                    return
            except httpx.TransportError:
                pass
            await asyncio.sleep(0.025)


class _SingleSend(httpx.AsyncBaseTransport):
    def __init__(self, transport, inspect_request, diagnostics=None, *, maximum=1):
        self.transport = transport
        self.inspect_request = inspect_request
        self.diagnostics = diagnostics
        self.maximum = maximum
        self.sent = 0

    async def handle_async_request(self, request):
        if self.sent >= self.maximum:
            raise NativeFixtureError(
                "The native fixture admitted more than one provider request"
                if self.maximum == 1
                else "The native fixture exceeded its provider request count"
            )
        self.inspect_request(request)
        self.sent += 1
        if self.diagnostics is not None:
            self.diagnostics.bump("provider_transport_send")
        response = await self.transport.handle_async_request(request)
        if self.diagnostics is not None:
            self.diagnostics.bump("provider_http_result")
            self.diagnostics.provider_http_status = response.status_code
        return response

    async def aclose(self):
        await self.transport.aclose()


_DOCKER_FIXTURE_UNAVAILABLE = (
    not _IMAGE or sys.platform != "linux" or getattr(os, "geteuid", lambda: -1)() != 0
)


@pytest.mark.skipif(
    _DOCKER_FIXTURE_UNAVAILABLE,
    reason="Set SAKURA_CODEX_TEXT_FIXTURE_IMAGE to a pinned local Linux image ID and run the isolated Docker fixture as root",
)
@pytest.mark.asyncio
@pytest.mark.parametrize("model_id", [_MODEL, "spark-x2.6"])
async def test_pinned_codex_text_turn_through_unix_ipc_and_ledger(
    sql_runtime, model_id
):
    from backend.core.ai_protocol.models import ProtocolFamily
    from tests.test_unified_client_fallback import _candidate

    candidate = _candidate(
        ProtocolFamily.OPENAI_RESPONSES,
        model_id,
        account_id="fixture-account",
        credential="",
    )
    candidate = replace(
        candidate, endpoint=replace(candidate.endpoint, chat_path="responses")
    )
    diagnostics = NativeFixtureDiagnostics()
    try:
        result = await _run_native_text_turn(
            sql_runtime,
            candidate,
            live=False,
            diagnostics=diagnostics,
        )
    finally:
        print(json.dumps({"native_diagnostics": diagnostics.report()}))
    assert result["exact_marker"] and result["native_turn"] == "completed"
    assert (
        result["ledger_state"] == "usage_known" and result["isolated_charge_recorded"]
    )
    assert (result["ledger_input"], result["ledger_output"]) == (17, 5)
    print(json.dumps(result))


@pytest.mark.skipif(
    not _ENROLLED_IMAGE
    or sys.platform != "linux"
    or getattr(os, "geteuid", lambda: -1)() != 0,
    reason="Set SAKURA_CODEX_ENROLLED_FIXTURE_IMAGE to a verified labeled local image ID",
)
@pytest.mark.asyncio
async def test_enrolled_deployment_factories_keep_container_unmounted_and_revoke(
    sql_runtime,
):
    from backend.core.ai_protocol.models import ProtocolFamily
    from tests.test_unified_client_fallback import _candidate

    candidate = _candidate(
        ProtocolFamily.OPENAI_RESPONSES,
        _MODEL,
        account_id="fixture-account",
        credential="",
    )
    candidate = replace(
        candidate, endpoint=replace(candidate.endpoint, chat_path="responses")
    )
    result = await _run_native_text_turn(
        sql_runtime,
        candidate,
        live=False,
        enrolled=True,
        diagnostics=NativeFixtureDiagnostics(),
    )
    assert result["native_turn"] == "completed" and result["exact_marker"]
    assert result["provider_calls"] == 1 and result["deployment_authority_revoked"]
    assert (result["ledger_input"], result["ledger_output"]) == (17, 5)
    print(json.dumps(result))


@pytest.mark.skipif(
    not _ENROLLED_IMAGE
    or sys.platform != "linux"
    or getattr(os, "geteuid", lambda: -1)() != 0,
    reason="Set SAKURA_CODEX_ENROLLED_FIXTURE_IMAGE to a verified labeled local image ID",
)
@pytest.mark.asyncio
async def test_enrolled_native_read_tool_turn_meters_both_provider_legs(sql_runtime):
    from backend.core.ai_protocol.models import ProtocolFamily
    from tests.test_unified_client_fallback import _candidate

    candidate = _candidate(
        ProtocolFamily.OPENAI_RESPONSES,
        _MODEL,
        account_id="fixture-account",
        credential="",
    )
    candidate = replace(
        candidate, endpoint=replace(candidate.endpoint, chat_path="responses")
    )
    diagnostics = NativeFixtureDiagnostics()
    try:
        result = await _run_native_text_turn(
            sql_runtime,
            candidate,
            live=False,
            enrolled=True,
            tool_turn=True,
            diagnostics=diagnostics,
        )
    finally:
        print(json.dumps({"native_diagnostics": diagnostics.report()}))
    assert result["native_turn"] == "completed" and result["exact_marker"]
    assert result["provider_calls"] == 2 and result["tool_calls"] == 1
    assert result["ledger_tokens"] == [(14, 6), (23, 7)]
    assert result["wallet_debit_units"] == 20_400
    print(json.dumps(result))


@pytest.mark.skipif(
    _DOCKER_FIXTURE_UNAVAILABLE
    or not _LIVE_ROLE
    or _LIVE_READ_TOOL
    and not _ENROLLED_IMAGE,
    reason="Live smoke requires explicit SAKURA_CODEX_TEXT_LIVE_ROLE and the pinned local Linux image",
)
@pytest.mark.asyncio
async def test_pinned_codex_text_turn_with_configured_provider(sql_runtime):
    from loguru import logger

    from backend.core.log_sanitizer import sanitize_exception_text, sensitive_log_scope

    # This opt-in process emits only the fixture's bounded evidence. Existing
    # application, SDK and SQL logs do not need to expose its live traffic.
    logger.disable("backend")
    library_names = ("httpx", "httpcore", "sqlalchemy.engine")
    library_levels = {name: logging.getLogger(name).level for name in library_names}
    for name in library_names:
        logging.getLogger(name).setLevel(logging.CRITICAL + 1)
    diagnostics = NativeFixtureDiagnostics()
    try:
        projection = responses_projection_enabled(
            os.getenv("SAKURA_CODEX_TEXT_PROJECT_RESPONSES", "")
        )
        route = await configured_route(
            _LIVE_ROLE, allow_compatible_projection=projection
        )
        candidate = route.candidate
        with sensitive_log_scope(
            candidate.credential,
            candidate.endpoint.base_url,
            *candidate.endpoint.extra_headers.values(),
        ):
            evidence = await _run_native_text_turn(
                sql_runtime,
                candidate,
                live=True,
                read_idle=route.read_idle,
                enrolled=_LIVE_READ_TOOL,
                tool_turn=_LIVE_READ_TOOL,
                diagnostics=diagnostics,
            )
            print(
                json.dumps(
                    {**evidence, "compatible_projection": route.compatible_projection}
                )
            )
            if not evidence["exact_marker"] or evidence["native_turn"] != "completed":
                raise NativeFixtureError(
                    "Native text marker or completion could not be verified"
                )
            if _LIVE_READ_TOOL:
                if (
                    evidence["tool_calls"] != 1
                    or evidence["provider_calls"] != 2
                    or len(evidence["ledger_tokens"]) != 2
                ):
                    raise NativeFixtureError(
                        "Configured read tool did not produce two metered legs"
                    )
            elif (
                evidence["ledger_state"] != "usage_known"
                or not evidence["isolated_charge_recorded"]
            ):
                raise NativeFixtureError(
                    "Reported provider Usage could not be verified in the isolated ledger"
                )
    except NativeFixtureError as exc:
        pytest.fail(sanitize_exception_text(exc), pytrace=False)
    except Exception:
        pytest.fail("Configured native smoke did not complete", pytrace=False)
    finally:
        print(json.dumps({"native_diagnostics": diagnostics.report()}))
        logger.enable("backend")
        for name, level in library_levels.items():
            logging.getLogger(name).setLevel(level)


async def _run_native_text_turn(
    sql_runtime,
    candidate,
    *,
    live: bool,
    diagnostics: NativeFixtureDiagnostics,
    read_idle: float = 8.0,
    enrolled: bool = False,
    tool_turn: bool = False,
):
    from sqlalchemy import select
    from sqlalchemy.orm import Session

    from backend.core.time_service import now_utc
    from backend.models.agent_team_models import AgentTeamTask
    from backend.models.ai_usage_models import AIUsageRecord
    from backend.models.billing_models import (
        BillingCallAttempt,
        BillingTransaction,
        BillingUsageCharge,
        BillingWallet,
    )
    from backend.models.service_execution_models import ServiceExecutionOwnership
    from backend.services.agent_team.sandbox_client import SandboxExecutionRunner
    from backend.services.agent_team.workspace_service import AgentTeamWorkspaceService
    from backend.services.billing_context import BillingContext, bind_billing_context
    from backend.services.billing_service import BillingService
    from backend.services.codex_app_server import CodexAppServerSession
    from backend.services.codex_deployment import app_codex_enrollment
    from backend.services.codex_provider_control import CodexProviderControl
    from backend.services.codex_registration_authority import CodexRegistrationAuthority
    from backend.services.execution_lease import run_with_lease
    from backend.services.service_execution_capacity import ExecutionOwnership
    from sandboxer.src.sakura_ai_sandboxer.codex_tool_policy import CodexReadToolSpec
    from tests.test_billing_usage_attribution import fund_and_price

    factory, engine, _ = sql_runtime
    model_id = candidate.model.model_id
    assert not tool_turn or (enrolled and (live or model_id == tool_fixture._MODEL))
    read_tool = (
        CodexReadToolSpec(
            name=tool_fixture._TOOL_SPEC["name"],
            description=tool_fixture._TOOL_SPEC["description"],
            input_schema=tool_fixture._TOOL_SPEC["inputSchema"],
        )
        if tool_turn
        else None
    )
    image = _ENROLLED_IMAGE if enrolled else _IMAGE
    assert image is not None
    price = await fund_and_price(
        factory, provider=candidate.provider.id, model=model_id
    )
    async with factory() as db:
        current_price = await BillingService(db).publish_price(
            candidate.provider.id,
            model_id,
            "chat",
            price,
            actor_id=1,
            account_id=candidate.account_id,
        )
        await db.commit()
        price_id = current_price.id
        price_snapshot = dict(current_price.config)

    label = "s745-native-" + uuid4().hex[:14]
    context = BillingContext(1, "native-codex-fixture", "agent", {"agent_task_id": 73})
    owner = ExecutionOwnership(
        uuid4().hex, context.operation_id, "agent", "native-smoke", 90
    )
    with tempfile.TemporaryDirectory(prefix="s745-nt-", dir="/tmp") as path:
        root = Path(path)
        workspace = root / "workspace" / "scratch"
        workspace.mkdir(parents=True)
        for name in ("authority", "daemon"):
            (root / name).mkdir(mode=0o750)
        (root / "authority").chmod(0o750)
        assert not list(workspace.iterdir())
        endpoint = str(root / "daemon" / "control.sock")
        if enrolled:
            from sakura_ai_sandboxer.codex_enrollment import (
                AUTHORITY_DIRECTORY,
                ENROLLMENT_SCHEMA,
                MANIFEST_NAME,
                PINNED_RELEASE,
            )

            control_root = root / "daemon"
            os.chown(control_root, 0, 9473)
            control_root.chmod(0o750)
            authority_root = control_root / AUTHORITY_DIRECTORY
            authority_root.mkdir()
            os.chown(authority_root, 0, 9473)
            authority_root.chmod(0o750)
            manifest = control_root / MANIFEST_NAME
            manifest.write_text(
                json.dumps(
                    {
                        "schema": ENROLLMENT_SCHEMA,
                        "release": PINNED_RELEASE,
                        "image_digest": image,
                        "model_id": model_id,
                        "app_uid": 0,
                        "app_gid": os.getegid(),
                        "daemon_uid": 0,
                        "daemon_gid": os.getegid(),
                        "socket_group": 9473,
                        **({"read_tools": True} if tool_turn else {}),
                    }
                ),
                encoding="ascii",
            )
            os.chown(manifest, 0, 9473)
            manifest.chmod(0o640)
            (workspace / "not-mounted.txt").write_text("Unexposed fixture file.")
        with Session(engine) as db:
            db.add(
                AgentTeamTask(
                    id=73,
                    title="Synthetic turn",
                    source_type="manual",
                    repo_full_name="fixture/plain-text",
                    repo_owner="fixture",
                    repo_name="plain-text",
                    workspace_path=str(workspace),
                    status="editing" if tool_turn else "iterating",
                    execution_round=1,
                    billing_operation_id=context.operation_id,
                )
            )
            db.add(
                ServiceExecutionOwnership(
                    token=owner.token,
                    owner_id=owner.owner_id,
                    operation_id=owner.operation_id,
                    user_id=context.user_id,
                    state="running",
                    feature="agent",
                    expires_at=now_utc() + timedelta(minutes=2),
                )
            )
            db.commit()

        async with AsyncExitStack() as authority_stack:
            if enrolled:
                enrollment = await authority_stack.enter_async_context(
                    app_codex_enrollment(endpoint)
                )
                assert enrollment is not None
            else:
                enrollment = None
                authority = CodexRegistrationAuthority()
                await authority_stack.enter_async_context(
                    authority.serve(
                        root / "authority",
                        daemon_uid=0,
                        daemon_gid=os.getegid(),
                    )
                )
            daemon = await asyncio.create_subprocess_exec(
                sys.executable,
                str(Path(__file__).resolve()),
                str(root),
                label,
                image,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
                env={
                    "PATH": "/usr/bin:/bin",
                    "PYTHONDONTWRITEBYTECODE": "1",
                    "SAKURA_CODEX_FIXTURE_MODEL": model_id,
                    "SAKURA_CODEX_DEPLOYMENT_FIXTURE": "1" if enrolled else "0",
                    "PYTHONPATH": os.pathsep.join(
                        (str(_ROOT), str(_ROOT / "sandboxer" / "src"))
                    ),
                },
            )
            try:
                async with httpx.AsyncClient(
                    transport=httpx.AsyncHTTPTransport(uds=endpoint),
                    base_url="http://sandboxd",
                    timeout=18,
                ) as client:
                    await _wait_ready(client, daemon)
                    runner = SandboxExecutionRunner(
                        str(workspace),
                        AgentTeamWorkspaceService(base_dir=workspace.parent),
                        socket_path=endpoint,
                        socket_root=str(root / "daemon"),
                        expected_runtime="docker",
                        expected_instance_id=label,
                        expected_runner_image_digest=image,
                        deploy_mode="source",
                    )
                    original_request = runner._request
                    registration = None

                    async def counted_request(method, path, payload=None, **options):
                        nonlocal registration
                        result = await original_request(
                            method, path, payload, **options
                        )
                        data = result.get("data", {})
                        if path == f"{_BASE}/registered":
                            diagnostics.bump("registration_accepted")
                            if tool_turn:
                                registration = (
                                    f"{_BASE}/{data['request_id']}",
                                    {"x-sakura-session-token": data["session_token"]},
                                )
                                await verify_container()
                        if (
                            path.endswith("/provider/request")
                            and data.get("state") == "ready"
                        ):
                            diagnostics.bump("provider_request_ready")
                        if (
                            path.endswith("/provider/frame")
                            and data.get("state") == "accepted"
                        ):
                            diagnostics.bump("provider_frame_accepted")
                        return result

                    runner._request = counted_request
                    with bind_billing_context(context):
                        control_factory = (
                            enrollment.create_control
                            if enrollment is not None
                            else CodexProviderControl
                        )
                        options = (
                            {} if enrollment is not None else {"authority": authority}
                        )
                        control = control_factory(
                            runner,
                            task_id=73,
                            execution_round=1,
                            owner=owner,
                            candidate=candidate,
                            read_idle=read_idle,
                            session_factory=factory,
                            read_tool=read_tool,
                            **options,
                        )
                        managed = None if tool_turn else await control.open()
                        wire = (
                            Wire(control, managed, client, diagnostics)
                            if managed
                            else None
                        )
                        native = CodexAppServerSession(wire) if wire else None
                        expected_url = httpx.URL(
                            candidate.endpoint.base_url + candidate.endpoint.chat_path
                        )
                        provider_inputs = []

                        def inspect_request(request):
                            body = json.loads(request.content)
                            expected_tools = (
                                [read_tool.provider()]
                                if read_tool is not None and transport.sent == 0
                                else []
                            )
                            if (
                                request.method != "POST"
                                or request.url != expected_url
                                or body.get("model") != model_id
                                or body.get("tools") != expected_tools
                                or body.get("store") is not False
                                or body.get("stream") is not True
                                or set(body)
                                - {
                                    "model",
                                    "input",
                                    "instructions",
                                    "stream",
                                    "store",
                                    "tools",
                                }
                            ):
                                raise NativeFixtureError(
                                    "The upstream request left the frozen model and tool scope"
                                )
                            if tool_turn:
                                supplied = body["input"]
                                assert isinstance(supplied, list) and supplied
                                if provider_inputs:
                                    prefix = provider_inputs[0]
                                    assert supplied[: len(prefix)] == prefix
                                    if not live:
                                        assert supplied[len(prefix) : -1] == [
                                            tool_fixture._PROVIDER_CALL
                                        ]
                                        assert (
                                            supplied[-1]["call_id"]
                                            == tool_fixture._CALL_ID
                                        )
                                    assert (
                                        supplied[-1]["output"] == tool_fixture._OUTPUT
                                    )
                                provider_inputs.append(supplied)
                            with Session(engine) as transaction:
                                states = sorted(
                                    transaction.scalars(
                                        select(BillingCallAttempt.state)
                                    )
                                )
                                if states != [
                                    "started",
                                    *(["usage_known"] * transport.sent),
                                ]:
                                    raise NativeFixtureError(
                                        "The native call was not admitted to the isolated ledger"
                                    )

                        def mock(request):
                            assert (
                                "authorization" not in request.headers
                                and "x-api-key" not in request.headers
                            )
                            return httpx.Response(
                                200,
                                stream=SyntheticSSE(
                                    model_id,
                                    tool_leg=transport.sent if tool_turn else None,
                                ),
                                headers={"Content-Type": "text/event-stream"},
                            )

                        transport = _SingleSend(
                            httpx.AsyncHTTPTransport(retries=0, trust_env=False)
                            if live
                            else httpx.MockTransport(mock),
                            inspect_request,
                            diagnostics,
                            maximum=2 if tool_turn else 1,
                        )

                        async def renew_fixture_lease():
                            with Session(engine) as transaction:
                                row = transaction.get(
                                    ServiceExecutionOwnership, owner.token
                                )
                                if row is None or row.state != "running":
                                    return False
                                row.renewed_at = now_utc()
                                row.expires_at = row.renewed_at + timedelta(
                                    seconds=owner.duration_seconds
                                )
                                transaction.commit()
                                return True

                        async def verify_container():
                            identifiers = (
                                await asyncio.to_thread(
                                    subprocess.check_output,
                                    [
                                        "docker",
                                        "ps",
                                        "-q",
                                        "--filter",
                                        f"label=ai.sakura.instance-id={label}",
                                    ],
                                )
                            ).split()
                            assert len(identifiers) == 1
                            info = json.loads(
                                await asyncio.to_thread(
                                    subprocess.check_output,
                                    ["docker", "inspect", identifiers[0]],
                                )
                            )[0]
                            assert (
                                info["HostConfig"]["NetworkMode"] == "none"
                                and info["HostConfig"]["ReadonlyRootfs"]
                            )
                            assert info["Config"]["User"] == "65532:65532"
                            mounts = {
                                m["Destination"]: m
                                for m in info["Mounts"]
                                if m["Type"] == "bind"
                            }
                            assert set(mounts) == (
                                {"/run/sakura-provider"}
                                if enrolled
                                else {"/workspace", "/run/sakura-provider"}
                            )
                            assert all(not mount["RW"] for mount in mounts.values())
                            if enrolled:
                                sentinel = workspace / "not-mounted.txt"
                                assert sentinel.stat().st_uid == 0
                                assert sentinel.read_text() == "Unexposed fixture file."
                            else:
                                assert Path(mounts["/workspace"]["Source"]) == workspace
                                assert not list(workspace.iterdir())
                            assert not {
                                field.partition("=")[0]
                                for field in info["Config"]["Env"]
                            } & {"OPENAI_API_KEY", "ANTHROPIC_API_KEY"}

                        try:
                            if native is not None:
                                await verify_container()
                                await asyncio.wait_for(native.initialize(), 10)
                                await asyncio.wait_for(
                                    native.open_thread(model=model_id), 10
                                )
                            text = []
                            handled = []

                            async def append(delta):
                                text.append(delta)

                            async def lookup(call):
                                assert not handled
                                assert call.tool == tool_fixture._TOOL
                                if not live:
                                    assert call.call_id == tool_fixture._CALL_ID
                                assert call.arguments == tool_fixture._ARGUMENTS
                                handled.append(call)
                                return tool_fixture._OUTPUT

                            async def run():
                                async with (
                                    httpx.AsyncClient(
                                        transport=transport, trust_env=False
                                    ) as provider,
                                    asyncio.timeout(None if live else 20),
                                ):
                                    if tool_turn:
                                        prompt = tool_fixture._USER_PROMPT
                                        if live:
                                            prompt += (
                                                f" After the lookup, reply with exactly "
                                                f"{tool_fixture._ANSWER} and no other text."
                                            )
                                        return await control.run_read_tool_turn(
                                            prompt,
                                            provider_client=provider,
                                            execute=lookup,
                                            on_delta=append,
                                        )
                                    async with asyncio.TaskGroup() as group:
                                        turn = group.create_task(
                                            native.run_turn(
                                                f"Return exactly {_MARKER} and nothing else.",
                                                on_delta=append,
                                            )
                                        )
                                        group.create_task(
                                            control.relay_once(
                                                managed, provider_client=provider
                                            )
                                        )
                                return turn.result()

                            result = await run_with_lease(
                                run,
                                renew_fixture_lease,
                                lease_seconds=owner.duration_seconds,
                            )
                            if wire is not None and (
                                transport.sent != 1
                                or wire.events.count("turn/completed") != 1
                                or wire.methods
                                != [
                                    "initialize",
                                    "initialized",
                                    "thread/start",
                                    "turn/start",
                                ]
                            ):
                                raise NativeFixtureError(
                                    "Native smoke did not complete exactly one provider lifecycle"
                                )
                            if enrolled:
                                await authority_stack.aclose()
                                path, headers = (
                                    registration
                                    if tool_turn
                                    else (wire.path, wire.headers)
                                )
                                status = await client.get(
                                    f"{path}/provider/status", headers=headers
                                )
                                assert status.status_code in {403, 409}
                            if tool_turn:
                                async with factory() as db:
                                    service = BillingService(db)
                                    await service.finish_operation(
                                        context.operation_id, "completed"
                                    )
                                    await db.commit()
                                async with factory() as db:
                                    await BillingService(db).finish_operation(
                                        context.operation_id, "completed"
                                    )
                                    await db.commit()
                                with Session(engine) as transaction:
                                    attempts = transaction.scalars(
                                        select(BillingCallAttempt)
                                    ).all()
                                    usages = transaction.scalars(
                                        select(AIUsageRecord).order_by(AIUsageRecord.id)
                                    ).all()
                                    charges = transaction.scalars(
                                        select(BillingUsageCharge)
                                    ).all()
                                    debit = transaction.scalars(
                                        select(BillingTransaction).where(
                                            BillingTransaction.operation_id
                                            == context.operation_id,
                                            BillingTransaction.kind == "consumption",
                                        )
                                    ).one()
                                    wallet = transaction.get(
                                        BillingWallet, context.user_id
                                    )
                                    assert (
                                        len(attempts)
                                        == len(usages)
                                        == len(charges)
                                        == 2
                                    )
                                    assert {a.call_id for a in attempts} == {
                                        u.actual_call_id for u in usages
                                    }
                                    assert all(
                                        a.state == "usage_known"
                                        and a.account_id == candidate.account_id
                                        and a.price_profile_id == price_id
                                        and a.price_snapshot == price_snapshot
                                        for a in attempts
                                    )
                                    assert {c.usage_record_key for c in charges} == {
                                        u.record_key for u in usages if u.usage_complete
                                    }
                                    assert {c.id for c in charges} == set(
                                        debit.snapshot["usage_charges"]
                                    )
                                    assert (
                                        wallet.balance_units
                                        == 100_000_000 + debit.delta_units
                                    )
                                    assert wallet.reserved_units == 0
                                    return {
                                        "native_turn": result.status,
                                        "exact_marker": "".join(text).strip()
                                        == tool_fixture._ANSWER,
                                        "tool_calls": len(handled),
                                        "provider_calls": transport.sent,
                                        "ledger_tokens": [
                                            (u.input_tokens, u.output_tokens)
                                            for u in usages
                                        ],
                                        "wallet_debit_units": -debit.delta_units,
                                    }
                            with Session(engine) as transaction:
                                attempt = transaction.scalars(
                                    select(BillingCallAttempt)
                                ).one()
                                usage = transaction.scalars(
                                    select(AIUsageRecord)
                                ).one_or_none()
                                charge = transaction.scalars(
                                    select(BillingUsageCharge)
                                ).one_or_none()
                                if attempt.account_id != candidate.account_id:
                                    raise NativeFixtureError(
                                        "The isolated ledger recorded a different account"
                                    )
                                if (
                                    attempt.price_profile_id != price_id
                                    or attempt.price_snapshot != price_snapshot
                                ):
                                    raise NativeFixtureError(
                                        "The isolated ledger did not freeze the current account price"
                                    )
                                complete_usage = (
                                    usage is not None
                                    and usage.usage_complete
                                    and usage.input_tokens is not None
                                    and usage.output_tokens is not None
                                )
                                return {
                                    "native_turn": result.status,
                                    "exact_marker": "".join(text).strip() == _MARKER,
                                    "provider_calls": transport.sent,
                                    "provider_mode": "configured"
                                    if live
                                    else "synthetic",
                                    "ledger_state": attempt.state,
                                    "ledger_input": usage.input_tokens
                                    if complete_usage
                                    else None,
                                    "ledger_output": usage.output_tokens
                                    if complete_usage
                                    else None,
                                    "isolated_charge_recorded": bool(
                                        complete_usage
                                        and charge is not None
                                        and charge.usage_record_key == usage.record_key
                                        and charge.price_profile_id == price_id
                                        and all(
                                            charge.snapshot.get(key) == value
                                            for key, value in price_snapshot.items()
                                        )
                                    ),
                                    "native_usage_diagnostic": result.usage_event_observed,
                                    "network_none": True,
                                    "no_repository": True,
                                    "deployment_authority_revoked": enrolled,
                                }
                        finally:
                            if native is not None:
                                await native.aclose()
            finally:
                if daemon.returncode is None:
                    daemon.terminate()
                    try:
                        await asyncio.wait_for(daemon.wait(), 15)
                    except TimeoutError:
                        daemon.kill()
                        await daemon.wait()
                diagnostics.merge_socket_snapshot(root / "daemon" / "probe.json")
                with Session(engine) as transaction:
                    diagnostics.set_count(
                        "ledger_attempts",
                        len(transaction.scalars(select(BillingCallAttempt)).all()),
                    )
                    diagnostics.set_count(
                        "ledger_usage_rows",
                        len(transaction.scalars(select(AIUsageRecord)).all()),
                    )
                assert not (
                    await asyncio.to_thread(
                        subprocess.check_output,
                        [
                            "docker",
                            "ps",
                            "-aq",
                            "--filter",
                            f"label=ai.sakura.instance-id={label}",
                        ],
                    )
                ).strip()


if __name__ == "__main__":
    root, instance, image = sys.argv[1:]
    asyncio.run(_serve_daemon(Path(root), instance, image))
