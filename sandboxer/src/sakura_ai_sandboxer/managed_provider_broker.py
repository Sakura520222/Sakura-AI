"""Single-call handoff between sandboxd's provider socket and the trusted App."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import AsyncGenerator, Callable
from typing import Literal
from uuid import NAMESPACE_URL, uuid5

from pydantic import Field, StrictFloat, StrictInt, StrictStr, model_validator

from .errors import InvalidRequestError, RequestConflictError, RuntimeUnavailableError
from .managed_protocol import ManagedBackendStart
from .models import StrictModel
from .provider_socket import (
    PROVIDER_READ_PROGRESS_FRAME,
    ProviderSocketBinding,
    validate_provider_request,
)

MAX_FRAME_BYTES = 256 * 1024
_TEXT_EVENTS = frozenset(
    {
        "response.created",
        "response.in_progress",
        "response.completed",
        "response.output_item.added",
        "response.output_item.done",
        "response.content_part.added",
        "response.content_part.done",
        "response.output_text.delta",
        "response.output_text.done",
        "response.refusal.delta",
        "response.refusal.done",
        "response.reasoning_summary_part.added",
        "response.reasoning_summary_part.done",
        "response.reasoning_summary_text.delta",
        "response.reasoning_summary_text.done",
        "response.reasoning_text.delta",
        "response.reasoning_text.done",
    }
)


def _text_part(part: object) -> bool:
    if not isinstance(part, dict):
        return False
    if part.get("type") == "output_text":
        return (
            not set(part) - {"type", "text", "annotations", "logprobs"}
            and isinstance(part.get("text"), str)
            and part.get("annotations", []) == []
            and part.get("logprobs", []) == []
        )
    return (
        part.get("type") == "refusal"
        and set(part) == {"type", "refusal"}
        and isinstance(part["refusal"], str)
    )


def _reasoning_text(parts: object, *, kind: str) -> bool:
    return isinstance(parts, list) and all(
        isinstance(part, dict)
        and set(part) == {"type", "text"}
        and part["type"] == kind
        and isinstance(part["text"], str)
        for part in parts
    )


def _text_output_item(item: object) -> bool:
    if not isinstance(item, dict):
        return False
    if item.get("type") == "message":
        content = item.get("content")
        return (
            not set(item) - {"type", "id", "role", "status", "content", "phase"}
            and item.get("role") == "assistant"
            and isinstance(content, list)
            and all(map(_text_part, content))
        )
    return (
        item.get("type") == "reasoning"
        and not set(item)
        - {"type", "id", "status", "summary", "content", "encrypted_content"}
        and item.get("encrypted_content") is None
        and _reasoning_text(item.get("summary", []), kind="summary_text")
        and (
            item.get("content") is None
            or _reasoning_text(item["content"], kind="reasoning_text")
        )
    )


class RegisteredProviderStart(ManagedBackendStart):
    task_id: StrictInt = Field(gt=0)
    execution_round: StrictInt = Field(ge=0)
    lease_fingerprint: StrictStr = Field(pattern=r"^[a-f0-9]{64}$")
    image_digest: StrictStr = Field(min_length=71, max_length=326)
    model_id: StrictStr = Field(min_length=1, max_length=255)
    read_idle_seconds: StrictFloat = Field(gt=0.0, allow_inf_nan=False)


class ProviderFrame(StrictModel):
    call_id: StrictStr = Field(pattern=r"^[a-f0-9]{32}$")
    sequence: StrictInt = Field(ge=0, le=2**31)
    kind: Literal["event", "progress", "completed"]
    event: dict | None = None

    @model_validator(mode="after")
    def validate_payload(self):
        if (self.event is not None) != (self.kind == "event"):
            raise ValueError("invalid provider frame")
        return self


class ProviderBroker:
    """Retain one request and at most the next output frame for one session."""

    def __init__(
        self,
        registration: RegisteredProviderStart,
        *,
        maximum_request_bytes: int,
        on_progress: Callable[[], None],
    ) -> None:
        self.registration = registration
        self.call_id = uuid5(
            NAMESPACE_URL,
            f"sakura:codex-call:{registration.task_id}:{registration.execution_round}"
            f":{registration.request_id}",
        ).hex
        self._maximum_request_bytes = maximum_request_bytes
        self._progress = on_progress
        self._wake = asyncio.Event()
        self._request: dict | None = None
        self._used = False
        self._revoked = False
        self._finished = False
        self._pending: ProviderFrame | None = None
        self._encoded: bytes | None = None
        self._next_sequence = 0
        self._last_digest: bytes | None = None
        self._completed_event = False
        self._response_id: str | None = None

    def binding(self, runtime_id: str) -> ProviderSocketBinding:
        return ProviderSocketBinding(
            runtime_id,
            self.registration.model_id,
            self.open_stream,
            self.registration.read_idle_seconds,
        )

    def revoke(self) -> None:
        self._revoked = True
        self._request = None
        self._pending = None
        self._encoded = None
        self._wake.set()

    def state(self) -> str:
        if self._revoked:
            raise RequestConflictError("managed provider stream is revoked")
        if self._finished:
            return "finished"
        return "pending" if self._request is None else "ready"

    def request(self) -> dict:
        state = self.state()
        if state != "ready":
            return {"state": state}
        # HTTP disconnects may lose the poll response. Read the same call
        # identity on retry; the App billing ledger decides whether to send.
        return {
            "state": "ready",
            "call_id": self.call_id,
            "payload": self._request,
            "next_sequence": self._next_sequence,
        }

    def publish(self, frame: ProviderFrame) -> dict:
        if self._revoked or frame.call_id != self.call_id:
            raise RequestConflictError("managed provider call does not match")
        try:
            raw = json.dumps(
                frame.event, ensure_ascii=True, allow_nan=False, separators=(",", ":")
            ).encode()
        except ValueError, RecursionError:
            raise InvalidRequestError("managed provider event is invalid") from None
        data = b"data: " + raw + b"\n\n"
        if len(data) > MAX_FRAME_BYTES:
            raise InvalidRequestError("managed provider event exceeds its limit")
        digest = hashlib.sha256(frame.kind.encode() + b"\x00" + raw).digest()
        if frame.sequence == self._next_sequence - 1 and digest == self._last_digest:
            return {"state": "accepted", "sequence": frame.sequence}
        if (
            self._request is None
            or self._finished
            or frame.sequence != self._next_sequence
        ):
            raise RequestConflictError("managed provider sequence does not match")
        completing = (
            frame.kind == "completed"
            and self._completed_event
            and self._pending is not None
            and self._pending.kind == "event"
        )
        if self._pending is not None and not completing:
            return {"state": "pending", "sequence": frame.sequence}

        if frame.kind == "event":
            assert frame.event is not None
            self._accept_event(frame.event)
        elif frame.kind == "completed" and not self._completed_event:
            raise RequestConflictError("managed provider completion was not observed")

        self._pending = frame
        if not completing:
            self._encoded = data
        self._next_sequence += 1
        self._last_digest = digest
        self._progress()
        self._wake.set()
        return {"state": "accepted", "sequence": frame.sequence}

    def _accept_event(self, event: dict) -> None:
        kind = event.get("type")
        if (
            self._completed_event
            or not isinstance(kind, str)
            or kind not in _TEXT_EVENTS
        ):
            raise InvalidRequestError("managed provider event is not admitted")
        if kind in {"response.output_item.added", "response.output_item.done"}:
            item = event.get("item")
            if not _text_output_item(item):
                raise InvalidRequestError(
                    "managed provider tool output is not admitted"
                )
        if kind in {"response.content_part.added", "response.content_part.done"}:
            part = event.get("part")
            if not _text_part(part):
                raise InvalidRequestError("managed provider content is not admitted")
        if kind in {"response.created", "response.completed"}:
            response = event.get("response")
            if (
                not isinstance(response, dict)
                or response.get("model") != self.registration.model_id
            ):
                raise InvalidRequestError("managed provider event model does not match")
            identity, output = response.get("id"), response.get("output", [])
            if (
                not isinstance(identity, str)
                or not identity
                or len(identity) > 255
                or response.get("tools", []) != []
                or not isinstance(output, list)
                or "attachments" in response
                or not all(map(_text_output_item, output))
            ):
                raise InvalidRequestError("managed provider response is not admitted")
            if kind == "response.created" and self._response_id is None:
                self._response_id = identity
                return
            if (
                kind == "response.completed"
                and identity == self._response_id
                and response.get("status") == "completed"
            ):
                self._completed_event = True
                return
            raise InvalidRequestError(
                "managed provider response identity does not match"
            )
        if self._response_id is None:
            raise InvalidRequestError("managed provider start was not observed")

    async def open_stream(self, request: dict) -> AsyncGenerator[bytes]:
        if self._revoked or self._used:
            raise RuntimeUnavailableError(
                "managed provider request is no longer available"
            )
        self._used = True
        validate_provider_request(request, self.registration.model_id)
        if (
            len(json.dumps(request, ensure_ascii=True).encode())
            > self._maximum_request_bytes
        ):
            raise InvalidRequestError(
                "managed provider request exceeds its control limit"
            )
        self._request = request.copy()
        self._progress()
        try:
            while not self._revoked:
                if self._pending is None or (
                    self._completed_event and self._pending.kind == "event"
                ):
                    # Native Codex may close HTTP immediately on the last
                    # event. Hold it until the App seals the metered stream.
                    self._wake.clear()
                    await self._wake.wait()
                    continue
                frame, encoded = self._pending, self._encoded
                self._pending = None
                self._encoded = None
                assert encoded is not None
                if frame.kind == "completed":
                    self._finished = True
                    yield encoded
                    return
                yield (
                    PROVIDER_READ_PROGRESS_FRAME
                    if frame.kind == "progress"
                    else encoded
                )
            raise RuntimeUnavailableError("managed provider stream was revoked")
        finally:
            self._request = None
            if not self._finished:
                self.revoke()
