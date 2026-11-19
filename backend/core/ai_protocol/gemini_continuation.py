"""Private Gemini tool continuation limited to one actively executing Chat turn."""

import hashlib
import hmac
import json
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, field, replace
from secrets import token_bytes
from typing import Any

from backend.core.ai_protocol.models import (
    ProtocolFamily,
    ResolvedEndpoint,
    ResolvedModel,
    UnifiedRequest,
    UnifiedToolCall,
)


def _canonical_arguments(arguments: str) -> str | None:
    try:
        value = json.loads(arguments or "{}")
        return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except TypeError, ValueError:
        return None


@dataclass(repr=False)
class _OriginalCall:
    name: str
    arguments: str
    part: dict[str, Any]


@dataclass(repr=False)
class GeminiRoute:
    """The original provider Part stays out of normalized stream and message data."""

    wire_key: str
    _calls: dict[str, _OriginalCall | None] = field(default_factory=dict)
    _closed: bool = False

    def remember(self, call: UnifiedToolCall, part: dict[str, Any]) -> None:
        if self._closed or not call.id or not call.name:
            return
        arguments = _canonical_arguments(call.arguments)
        if arguments is None:
            return
        original = _OriginalCall(call.name, arguments, deepcopy(part))
        existing = self._calls.setdefault(call.id, original)
        if existing != original:
            # Do not choose which provider Part to send for a reused ID.
            self._calls[call.id] = None

    def lookup(self, call: UnifiedToolCall) -> dict[str, Any] | None:
        original = self._calls.get(call.id)
        if (
            original
            and original.name == call.name
            and original.arguments == _canonical_arguments(call.arguments)
        ):
            return deepcopy(original.part)
        return None

    def clear(self) -> None:
        self._closed = True
        self._calls.clear()


@dataclass(repr=False)
class _Turn:
    key: bytes = field(default_factory=lambda: token_bytes(32))
    routes: dict[str, GeminiRoute] = field(default_factory=dict)
    closed: bool = False


_turn: ContextVar[_Turn | None] = ContextVar("gemini_active_chat_turn", default=None)


@contextmanager
def gemini_chat_turn() -> Iterator[None]:
    active = _Turn()
    token = _turn.set(active)
    try:
        yield
    finally:
        active.closed = True
        for route in active.routes.values():
            route.clear()
        active.routes.clear()
        _turn.reset(token)


def _digest(key: bytes, identity: list[Any]) -> str:
    raw = json.dumps(identity, sort_keys=True).encode()
    return hmac.new(key, raw, hashlib.sha256).hexdigest()


def _wire_key(
    active: _Turn, model: str, endpoint: ResolvedEndpoint, credential: str
) -> str:
    return _digest(
        active.key,
        [
            model,
            endpoint.base_url,
            endpoint.chat_path,
            endpoint.extra_headers,
            credential,
        ],
    )


def bind_gemini_route(
    request: UnifiedRequest, candidate: ResolvedModel
) -> UnifiedRequest:
    active = _turn.get()
    route_key = None
    if (
        active is not None
        and not active.closed
        and candidate.effective_protocol is ProtocolFamily.GEMINI_NATIVE
        and candidate.account_id
    ):
        wire_key = _wire_key(
            active, candidate.model.model_id, candidate.endpoint, candidate.credential
        )
        route_key = _digest(
            active.key, [candidate.provider.id, candidate.account_id, wire_key]
        )
        if route_key not in active.routes:
            active.routes[route_key] = GeminiRoute(wire_key)
    return (
        request
        if route_key == request._gemini_route
        else replace(request, _gemini_route=route_key)
    )


def get_gemini_route(
    request: UnifiedRequest,
    endpoint: ResolvedEndpoint,
    credential: str,
) -> GeminiRoute | None:
    active = _turn.get()
    if active is None or active.closed or not request._gemini_route:
        return None
    route = active.routes.get(request._gemini_route)
    if route and route.wire_key == _wire_key(
        active, request.model, endpoint, credential
    ):
        return route
    return None


def gemini_request_redactions(arguments: dict[str, Any]) -> tuple[str, ...]:
    request = arguments["request"]
    route = get_gemini_route(request, arguments["endpoint"], arguments["credential"])
    if route is None:
        return ()
    signatures = []
    for message in request.messages:
        if message.role != "assistant":
            continue
        for call in message.tool_calls or ():
            part = route.lookup(call)
            if part is not None:
                for key in ("thoughtSignature", "thought_signature"):
                    signature = part.get(key)
                    if isinstance(signature, str) and signature:
                        signatures.append(signature)
    return tuple(signatures)
