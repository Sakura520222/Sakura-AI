"""FastAPI application for the independent sandboxd protocol."""

from __future__ import annotations

import json
import time
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any, cast

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from . import PROTOCOL_VERSION, __version__
from .config import SandboxdConfig
from .errors import InvalidRequestError, SandboxError
from .managed_protocol import ManagedBackendStart
from .managed_provider_broker import (
    MAX_FRAME_BYTES,
    ProviderFrame,
    RegisteredProviderStart,
)
from .managed_sessions import ManagedBackendRuntime, ManagedBackendSessions
from .models import ErrorCode, ExecutionRequest, validate_protocol_envelope
from .runtime import RuntimeAdapter
from .service import SandboxExecutionService


def _success(
    data: dict[str, Any],
    status_code: int = 200,
    *,
    max_response_bytes: int | None = None,
) -> JSONResponse:
    payload = {
        "protocol_version": PROTOCOL_VERSION,
        "sandboxd_version": __version__,
        "data": data,
    }
    if max_response_bytes is not None:
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode(
            "utf-8"
        )
        if len(encoded) > max_response_bytes:
            return _error(
                "OUTPUT_LIMIT",
                "sandboxd response exceeds the byte limit",
                413,
                max_response_bytes=max_response_bytes,
            )
    return JSONResponse(
        payload,
        status_code=status_code,
        headers={"Cache-Control": "no-store"},
    )


def _error(
    error: str,
    detail: str | None = None,
    status_code: int = 500,
    *,
    max_response_bytes: int | None = None,
) -> JSONResponse:
    payload: dict[str, Any] = {
        "protocol_version": PROTOCOL_VERSION,
        "sandboxd_version": __version__,
        "error": error,
    }
    if detail:
        payload["detail"] = detail
    if max_response_bytes is not None:
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode(
            "utf-8"
        )
        if len(encoded) > max_response_bytes:
            # Error details are diagnostic only.  Drop them before allowing a
            # response to exceed the configured envelope budget.
            payload.pop("detail", None)
    return JSONResponse(payload, status_code=status_code)


def create_app(
    config: SandboxdConfig | None = None,
    *,
    runtime: RuntimeAdapter | None = None,
    managed_models: frozenset[str] = frozenset(),
    enrollment_image_digest: str | None = None,
    authorize_provider_registration: Callable[[RegisteredProviderStart], Awaitable[bool]] | None = None,
) -> FastAPI:
    """Build an ASGI app; tests inject ``FakeRuntimeAdapter`` here."""

    service = SandboxExecutionService(config, runtime)
    opencode_image = getattr(service.runtime, "opencode_image_reference", None)
    claude_image = getattr(service.runtime, "claude_image_reference", None)
    # A future managed runtime must be the same trusted adapter as /exec so it
    # can share workspace leases and cancellation ownership.
    managed_runtime = (
        cast(ManagedBackendRuntime, service.runtime)
        if (managed_models or opencode_image or claude_image) and callable(getattr(service.runtime, "open_backend", None))
        else None
    )
    sessions = ManagedBackendSessions(
        service.config, managed_runtime, managed_models,
        opencode_image_reference=opencode_image,
        claude_image_reference=claude_image,
        authorize_provider=authorize_provider_registration,
        enrollment_image_digest=enrollment_image_digest,
        codex_isolated_executor=getattr(service.runtime, "codex_isolated_executor", False) is True,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        recover_orphans = getattr(service.runtime, "recover_orphans", None)
        if service.runtime.name == "docker":
            validate_egress_network = getattr(
                service.runtime,
                "validate_egress_network",
                None,
            )
            if service.config.egress_network not in {"none", "bridge"}:
                # Named networks are deployment-owned capabilities.  They
                # must be present before the daemon publishes a healthy UDS;
                # otherwise full_access would be persisted successfully but
                # fail only on the first execution.
                if not callable(validate_egress_network):
                    raise RuntimeError(
                        "Docker runtime cannot validate its configured egress network"
                    )
                await validate_egress_network(
                    deadline=time.monotonic()
                    + service.config.cleanup_margin_seconds
                )
            # A Docker daemon must never advertise a usable socket before it
            # has removed only its own orphaned task containers.  Missing
            # recovery support is a startup error, not an ``unavailable``
            # runtime fallback.
            if not callable(recover_orphans):
                raise RuntimeError("Docker runtime does not implement orphan recovery")
            await recover_orphans(
                deadline=time.monotonic() + service.config.cleanup_margin_seconds
            )
            service.mark_runtime_ready()
        try:
            yield
        finally:
            try:
                await sessions.shutdown()
            finally:
                await service.shutdown()

    app = FastAPI(
        title="Sakura AI Sandbox Daemon",
        version=__version__,
        lifespan=lifespan,
    )
    app.state.sandbox_service = service
    app.state.managed_backend_sessions = sessions

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        del request, exc
        return _error(
            "INVALID_REQUEST",
            "request failed strict protocol validation",
            422,
            max_response_bytes=service.config.max_response_bytes,
        )

    @app.get("/v1/health")
    async def health() -> JSONResponse:
        return _success(
            service.health().model_dump(mode="json"),
            max_response_bytes=service.config.max_response_bytes,
        )

    @app.post("/v1/executions")
    async def execute(request: ExecutionRequest) -> JSONResponse:
        try:
            result = await service.execute(request)
        except SandboxError as exc:
            return _error(
                exc.code.value,
                exc.detail,
                exc.status_code,
                max_response_bytes=service.config.max_response_bytes,
            )
        except Exception:
            return _error(
                "INTERNAL_ERROR",
                "sandbox execution failed",
                500,
                max_response_bytes=service.config.max_response_bytes,
            )
        return _success(
            result.model_dump(mode="json"),
            max_response_bytes=service.config.max_response_bytes,
        )

    @app.post("/v1/executions/{request_id}/cancel")
    async def cancel(request_id: str) -> JSONResponse:
        # Route IDs are validated by the service lookup and are never echoed in
        # a runtime command.  Reject malformed IDs without revealing paths.
        if not request_id or len(request_id) > 128 or "/" in request_id or "\\" in request_id:
            return _error(
                "INVALID_REQUEST",
                "request id is invalid",
                422,
                max_response_bytes=service.config.max_response_bytes,
            )
        try:
            result = await service.cancel(request_id)
        except SandboxError as exc:
            return _error(
                exc.code.value,
                exc.detail,
                exc.status_code,
                max_response_bytes=service.config.max_response_bytes,
            )
        return _success(
            result.model_dump(mode="json"),
            max_response_bytes=service.config.max_response_bytes,
        )

    async def bounded_body(request: Request, limit: int) -> bytes:
        data = bytearray()
        async for chunk in request.stream():
            if len(data) + len(chunk) > limit:
                raise SandboxError(
                    ErrorCode.INVALID_REQUEST, "managed backend request exceeds its limit", 413
                )
            data.extend(chunk)
        return bytes(data)

    async def session_response(operation, status_code: int = 200) -> JSONResponse:
        try:
            data = await operation
        except SandboxError as exc:
            return _error(
                exc.code.value, exc.detail, exc.status_code,
                max_response_bytes=service.config.max_response_bytes,
            )
        except Exception:
            return _error(
                "INTERNAL_ERROR", "managed backend request failed",
                max_response_bytes=service.config.max_response_bytes,
            )
        return _success(data, status_code, max_response_bytes=service.config.max_response_bytes)

    @app.get("/v1/runtime-artifacts/{backend}")
    async def runtime_artifact(backend: str) -> JSONResponse:
        async def inspect_artifact():
            inspect_proof = getattr(service.runtime, "runtime_artifact_proof", None)
            proof = None
            if callable(inspect_proof) and backend in {"codex_app_server", "opencode", "claude_code"} and service.health().ready:
                proof = await inspect_proof(backend, deadline=time.monotonic() + service.config.cleanup_margin_seconds)
            return {"artifact": proof}

        return await session_response(inspect_artifact())

    @app.post("/v1/runtime-sessions")
    async def start_session(request: Request) -> JSONResponse:
        async def start():
            try:
                values = ManagedBackendStart.model_validate_json(await bounded_body(request, 1024))
            except ValidationError:
                raise InvalidRequestError("managed backend admission is invalid") from None
            return await sessions.open(values)

        return await session_response(start(), 201)

    @app.post("/v1/runtime-sessions/{request_id}/stdin/{sequence}")
    async def session_stdin(request: Request, request_id: str, sequence: int) -> JSONResponse:
        async def write():
            line = await bounded_body(request, sessions.max_line_bytes)
            return await sessions.write(
                request_id, request.headers.get("x-sakura-session-token"), sequence, line
            )

        return await session_response(write())

    @app.get("/v1/runtime-sessions/{request_id}/stdout/{sequence}")
    async def session_stdout(request: Request, request_id: str, sequence: int) -> JSONResponse:
        return await session_response(sessions.read(
            request_id, request.headers.get("x-sakura-session-token"), sequence
        ))

    @app.post("/v1/runtime-sessions/{request_id}/cancel")
    async def cancel_session(request: Request, request_id: str) -> JSONResponse:
        return await session_response(sessions.close(
            request_id, request.headers.get("x-sakura-session-token")
        ))

    if authorize_provider_registration is not None:
        # The normal entrypoint supplies no registration authority and
        # therefore exposes none of these control routes.
        @app.post("/v1/runtime-sessions/registered")
        async def open_registered_session(request: Request) -> JSONResponse:
            async def start():
                try:
                    scope = RegisteredProviderStart.model_validate_json(
                        await bounded_body(request, 2048)
                    )
                except ValidationError:
                    raise InvalidRequestError("managed provider admission is invalid") from None
                return await sessions.open(scope, registration=scope)

            return await session_response(start(), 201)

        @app.get("/v1/runtime-sessions/{request_id}/provider/request")
        async def provider_request(
            request: Request, request_id: str, ordinal: int | None = None,
        ) -> JSONResponse:
            return await session_response(sessions.provider_request(
                request_id, request.headers.get("x-sakura-session-token"), ordinal,
            ))

        @app.get("/v1/runtime-sessions/{request_id}/provider/status")
        async def provider_status(
            request: Request, request_id: str, ordinal: int | None = None,
        ) -> JSONResponse:
            return await session_response(sessions.provider_status(
                request_id, request.headers.get("x-sakura-session-token"), ordinal,
            ))

        @app.post("/v1/runtime-sessions/{request_id}/provider/frame")
        async def provider_frame(request: Request, request_id: str) -> JSONResponse:
            async def publish():
                try:
                    frame = ProviderFrame.model_validate_json(
                        await bounded_body(request, MAX_FRAME_BYTES + 1024)
                    )
                except ValidationError:
                    raise InvalidRequestError("managed provider frame is invalid") from None
                return await sessions.provider_frame(
                    request_id, request.headers.get("x-sakura-session-token"), frame,
                )

            return await session_response(publish())

    return app


__all__ = ["create_app", "validate_protocol_envelope"]
