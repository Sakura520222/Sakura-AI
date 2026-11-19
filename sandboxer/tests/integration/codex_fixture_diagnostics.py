"""Bounded, value-free diagnostics for the opt-in native Codex fixture."""

from __future__ import annotations

import json
from pathlib import Path

_COUNTERS = frozenset(
    {
        "initialize",
        "initialized",
        "thread_start",
        "turn_start",
        "approval_notice",
        "config_warning",
        "turn_completed",
        "native_error",
        "provider_socket_read",
        "provider_socket_rejected",
        "native_json_seen",
        "native_json_admitted",
        "native_json_rejected",
        "registration_accepted",
        "provider_request_ready",
        "provider_frame_accepted",
        "provider_transport_send",
        "provider_http_result",
        "ledger_attempts",
        "ledger_usage_rows",
    }
)
_BODY_FIELDS = frozenset(
    {
        "model",
        "input",
        "instructions",
        "store",
        "stream",
        "tools",
        "tool_choice",
        "parallel_tool_calls",
        "client_metadata",
        "include",
        "prompt_cache_key",
        "reasoning",
        "text",
        "temperature",
        "top_p",
        "truncation",
        "max_output_tokens",
        "max_tool_calls",
        "previous_response_id",
        "service_tier",
        "metadata",
        "response_format",
        "conversation",
        "prompt_cache_retention",
        "background",
        "safety_identifier",
    }
)
_ITEM_FIELDS = frozenset({"type", "role", "content", "id", "phase", "status"})
_NATIVE_ERRORS = frozenset(
    {
        "other",
        "unauthorized",
        "badRequest",
        "forbidden",
        "threadRollbackFailed",
        "contextWindowExceeded",
        "streamDisconnected",
        "httpConnectionFailed",
        "responseStreamConnectionFailed",
        "responseStreamDisconnected",
        "responseTooManyFailedAttempts",
        "sandboxError",
        "serverOverloaded",
        "usageLimitExceeded",
        "cyberPolicy",
        "responseStreamTimeout",
        "modelNotFound",
    }
)
_SOCKET_REJECTIONS = {
    "managed provider headers are too large": "headers_too_large",
    "managed provider request is incomplete": "http_request_incomplete",
    "managed provider endpoint is not allowed": "http_endpoint_rejected",
    "managed provider header is not allowed": "http_header_rejected",
    "managed provider request headers are invalid": "http_headers_rejected",
    "managed provider pipelining is disabled": "http_pipelining_rejected",
    "managed provider body is incomplete": "http_body_incomplete",
    "managed native Responses envelope is not admitted": "native_envelope_rejected",
    "managed native Responses selector is not admitted": "native_selectors_rejected",
    "managed native Responses message is invalid": "native_message_rejected",
    "managed native Responses message id is invalid": "native_message_id_rejected",
    "managed provider model or request fields are not admitted": "text_scope_rejected",
}
_SOCKET_CATEGORIES = frozenset(_SOCKET_REJECTIONS.values()) | {
    "unclassified",
    "socket_read_idle",
}

_JSON_KINDS = {
    type(None): "null",
    bool: "boolean",
    str: "string",
    int: "number",
    float: "number",
    dict: "object",
    list: "array",
}
_JSON_KIND_VALUES = frozenset(_JSON_KINDS.values())

_ROUTE_LABELS = {
    "initialize": "initialize",
    "initialized": "initialized",
    "thread/start": "thread_start",
    "turn/start": "turn_start",
    "configWarning": "config_warning",
    "turn/completed": "turn_completed",
}


def _count(value: object) -> int:
    return min(value, 1_000_000) if type(value) is int and value >= 0 else 0


def _http_status(value: object) -> int | None:
    return value if type(value) is int and 100 <= value <= 599 else None


class NativeFixtureDiagnostics:
    def __init__(self) -> None:
        self.counts: dict[str, int] = {}
        self.shape: dict = {}
        self.native_error: dict = {}
        self.provider_http_status: int | None = None
        self.socket_failure: str | None = None

    def bump(self, key: str) -> None:
        if key in _COUNTERS:
            self.counts[key] = _count(self.counts.get(key, 0) + 1)

    def set_count(self, key: str, value: int) -> None:
        if key in _COUNTERS:
            self.counts[key] = _count(value)

    def rpc(self, method: object) -> None:
        if isinstance(method, str) and method in _ROUTE_LABELS:
            self.bump(_ROUTE_LABELS[method])

    def record_error(self, error: object) -> None:
        self.bump("native_error")
        error = error if isinstance(error, dict) else {}
        info = error.get("codexErrorInfo")
        details = {}
        if isinstance(info, dict) and len(info) == 1:
            info, details = next(iter(info.items()))
        if not isinstance(details, dict):
            details = {}
        code = error.get("code")
        self.native_error = {
            "category": info
            if isinstance(info, str) and info in _NATIVE_ERRORS
            else "unclassified",
            "rpc_code": code
            if type(code) is int and -32768 <= code <= -32000
            else None,
            "http_status": _http_status(details.get("httpStatusCode")),
        }

    def record_body(self, body: dict, expected_model: str) -> None:
        inputs = body.get("input")
        items = (
            [item for item in inputs if isinstance(item, dict)]
            if isinstance(inputs, list)
            else []
        )
        tools = body.get("tools")
        self.shape = {
            "body_keys": sorted(_BODY_FIELDS.intersection(body)),
            "body_types": {
                key: _JSON_KINDS[type(body[key])]
                for key in sorted(_BODY_FIELDS.intersection(body))
                if type(body[key]) in _JSON_KINDS
            },
            "unknown_body_keys": _count(len(set(body) - _BODY_FIELDS)),
            "message_keys": sorted(
                set().union(*(_ITEM_FIELDS.intersection(item) for item in items))
            ),
            "unknown_message_keys": _count(
                sum(len(set(item) - _ITEM_FIELDS) for item in items)
            ),
            "model_matches": body.get("model") == expected_model,
            "message_count": _count(len(items)),
            "offered_tool_count": _count(len(tools)) if isinstance(tools, list) else 0,
        }

    def reject_socket(self, *, detail: str | None = None, idle: bool = False) -> None:
        self.bump("provider_socket_rejected")
        self.socket_failure = (
            "socket_read_idle"
            if idle
            else _SOCKET_REJECTIONS.get(detail, "unclassified")
        )

    def save_socket_snapshot(self, path: Path) -> None:
        pending = path.with_suffix(".tmp")
        try:
            pending.write_text(
                json.dumps(
                    {
                        "counts": self.counts,
                        "shape": self.shape,
                        "socket_failure": self.socket_failure,
                    }
                ),
                encoding="ascii",
            )
            pending.replace(path)
        except OSError:
            pass

    def merge_socket_snapshot(self, path: Path) -> None:
        try:
            with path.open("rb") as socket_output:
                payload = json.loads(socket_output.read(4_097))
            if not isinstance(payload, dict):
                return
            counts = payload["counts"]
            raw_shape = payload["shape"]
            failure = payload.get("socket_failure")
            if isinstance(failure, str) and failure in _SOCKET_CATEGORIES:
                self.socket_failure = failure
            if not isinstance(counts, dict) or not isinstance(raw_shape, dict):
                return
            for key in (
                "provider_socket_read",
                "provider_socket_rejected",
                "native_json_seen",
                "native_json_admitted",
                "native_json_rejected",
            ):
                self.set_count(key, counts.get(key, 0))
            if raw_shape:
                self.shape = {
                    "body_keys": sorted(
                        _BODY_FIELDS.intersection(
                            item
                            for item in raw_shape["body_keys"]
                            if isinstance(item, str)
                        )
                    ),
                    "body_types": {
                        key: value
                        for key, value in raw_shape.get("body_types", {}).items()
                        if key in _BODY_FIELDS
                        and isinstance(value, str)
                        and value in _JSON_KIND_VALUES
                    },
                    "unknown_body_keys": _count(raw_shape["unknown_body_keys"]),
                    "message_keys": sorted(
                        _ITEM_FIELDS.intersection(
                            item
                            for item in raw_shape["message_keys"]
                            if isinstance(item, str)
                        )
                    ),
                    "unknown_message_keys": _count(raw_shape["unknown_message_keys"]),
                    "message_count": _count(raw_shape["message_count"]),
                    "offered_tool_count": _count(raw_shape["offered_tool_count"]),
                    "model_matches": raw_shape.get("model_matches") is True,
                }
        except OSError, ValueError, TypeError, KeyError, AttributeError:
            return

    def report(self) -> dict:
        return {
            "counts": dict(sorted(self.counts.items())),
            "native_error": self.native_error,
            "provider_http_status": _http_status(self.provider_http_status),
            "socket_request_shape": self.shape,
            "socket_failure": self.socket_failure,
        }
