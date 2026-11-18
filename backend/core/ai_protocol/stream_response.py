"""Materialize a normalized provider response from an inactivity-bounded stream."""

from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from dataclasses import dataclass, field, replace

from backend.core.ai_protocol.errors import AIError
from backend.core.ai_protocol.models import (
    AIErrorCategory,
    ResolvedModel,
    StopReason,
    UnifiedRequest,
    UnifiedResponse,
    UnifiedResponseMeta,
    UnifiedStreamEvent,
    UnifiedToolCall,
    UnifiedUsage,
)
from backend.core.log_sanitizer import sensitive_log_scope


@dataclass
class _ToolBuffer:
    id: str = ""
    name: str = ""
    index: int | None = None
    argument_parts: list[str] = field(default_factory=list)


class _StreamResponse:
    def __init__(self):
        self.content: list[str] = []
        self.reasoning: list[str] = []
        self.tools: list[_ToolBuffer] = []
        self.tool_references: dict[tuple[str, int | str], _ToolBuffer] = {}
        self.usage: UnifiedUsage | None = None
        self.stop_reason: StopReason | None = None
        self.done = False
        self.output_started = False

    def _append_tool(self, event: UnifiedStreamEvent, call: UnifiedToolCall) -> None:
        references = []
        if event.tool_index is not None:
            references.append(("index", event.tool_index))
        if event.tool_reference:
            references.append(("ref", event.tool_reference))
        if call.id:
            references.append(("id", call.id))
        tool = next(
            (
                self.tool_references[key]
                for key in references
                if key in self.tool_references
            ),
            None,
        )
        if (
            tool is None
            and not references
            and self.tools
            and event.type == "tool_call_delta"
        ):
            tool = self.tools[-1]
        if tool is None:
            tool = _ToolBuffer()
            self.tools.append(tool)
        for key in references:
            other = self.tool_references.setdefault(key, tool)
            if other is not tool:
                raise AIError(
                    AIErrorCategory.UNKNOWN,
                    "Provider mixed references for distinct tool calls",
                )
        if (tool.id and call.id and tool.id != call.id) or (
            tool.name and call.name and tool.name != call.name
        ):
            raise AIError(
                AIErrorCategory.UNKNOWN, "Provider changed a streamed tool identity"
            )
        tool.id = call.id or tool.id
        tool.name = call.name or tool.name
        if event.tool_index is not None:
            tool.index = event.tool_index
        if not isinstance(call.arguments, str):
            raise AIError(
                AIErrorCategory.UNKNOWN,
                "Provider returned invalid streamed tool arguments",
            )
        if event.tool_arguments_complete:
            tool.argument_parts = [call.arguments]
        elif event.type != "tool_call_start" or not tool.argument_parts:
            if call.arguments:
                tool.argument_parts.append(call.arguments)

    def append(self, event: UnifiedStreamEvent) -> None:
        if event.usage is not None:
            self.usage = (
                event.usage
                if self.usage is None
                else self.usage.merge_snapshot(event.usage)
            )
        if event.stop_reason is not None:
            self.stop_reason = event.stop_reason
        if event.type == "error":
            raise AIError(
                AIErrorCategory.SERVER_ERROR, "Provider reported a streaming failure"
            )
        if event.type == "done":
            self.done = True
        elif event.type == "text_delta" and event.text:
            self.output_started = True
            self.content.append(event.text)
        elif event.type == "reasoning_delta" and event.text:
            self.output_started = True
            if event.reasoning_availability in (None, "provider_exposed"):
                self.reasoning.append(event.text)
        elif event.tool_call is not None:
            self.output_started = True
            self._append_tool(event, event.tool_call)

    def finish(self) -> UnifiedResponse:
        if not self.done:
            raise AIError(
                AIErrorCategory.NETWORK,
                "Provider stream closed before completion",
                usage_complete=False,
            )
        if not self.content and not self.tools:
            category = (
                AIErrorCategory.REFUSAL
                if self.stop_reason is StopReason.REFUSAL
                else AIErrorCategory.EMPTY_RESPONSE
            )
            raise AIError(
                category, "Provider stream returned no answer", usage=self.usage
            )
        if any(not tool.id or not tool.name for tool in self.tools):
            raise AIError(
                AIErrorCategory.UNKNOWN, "Provider returned an incomplete tool identity"
            )
        reason = self.stop_reason or StopReason.END_TURN
        if self.tools and reason == StopReason.END_TURN:
            reason = StopReason.TOOL_USE
        return UnifiedResponse(
            content="".join(self.content),
            tool_calls=[
                UnifiedToolCall(
                    tool.id, tool.name, "".join(tool.argument_parts) or "{}"
                )
                for tool in sorted(
                    self.tools, key=lambda item: (item.index is None, item.index or 0)
                )
            ],
            stop_reason=reason,
            usage=self.usage or UnifiedUsage(),
            reasoning_content="".join(self.reasoning) or None,
            meta=UnifiedResponseMeta(streamed=True),
        )

    def mark_failure(self, error: BaseException) -> None:
        if self.usage is not None:
            final_usage = getattr(error, "usage", None)
            error.usage = (
                self.usage.merge_snapshot(final_usage)
                if isinstance(final_usage, UnifiedUsage)
                else self.usage
            )
        if self.output_started:
            error.output_started = True
        if not self.done and (self.usage is not None or self.output_started):
            error.usage_complete = False


def can_stream_response(adapter, candidate: ResolvedModel) -> bool:
    return bool(
        candidate.model.capabilities.streaming
        and getattr(adapter, "supports_buffered_streaming", False) is True
    )


def as_buffered_stream_request(
    request: UnifiedRequest, candidate: ResolvedModel
) -> UnifiedRequest:
    return replace(
        request,
        stream=True,
        accept_buffered_response=True,
        include_stream_usage=getattr(
            candidate.model.capabilities, "stream_usage", True
        ),
    )


async def collect_stream_response(
    events: AsyncIterator[UnifiedStreamEvent],
    *,
    on_text: Callable[[str], Awaitable[None]] | None = None,
) -> UnifiedResponse:
    collector = _StreamResponse()
    try:
        async for event in events:
            collector.append(event)
            if on_text is not None and event.type == "text_delta" and event.text:
                await on_text(event.text)
        return collector.finish()
    except BaseException as error:
        collector.mark_failure(error)
        raise
    finally:
        close = getattr(events, "aclose", None)
        if close is not None:
            await close()


async def complete_provider_response(
    adapter,
    client,
    candidate: ResolvedModel,
    request: UnifiedRequest,
    *,
    timeout: float | None,
) -> UnifiedResponse:
    """Use the provider stream when available while keeping the ordinary response contract."""
    with sensitive_log_scope(candidate.credential):
        if can_stream_response(adapter, candidate):
            return await collect_stream_response(
                adapter.stream(
                    client,
                    candidate.endpoint,
                    candidate.credential,
                    as_buffered_stream_request(request, candidate),
                    timeout=timeout,
                )
            )
        return await adapter.chat(
            client,
            candidate.endpoint,
            candidate.credential,
            replace(request, stream=False),
            timeout=timeout,
        )


def response_events(response: UnifiedResponse) -> Iterator[UnifiedStreamEvent]:
    """Represent a buffered fallback without retaining the raw provider body."""
    if response.reasoning_content:
        yield UnifiedStreamEvent(
            type="reasoning_delta",
            text=response.reasoning_content,
            reasoning_availability="provider_exposed",
        )
    if response.content:
        yield UnifiedStreamEvent(type="text_delta", text=response.content)
    for index, call in enumerate(response.tool_calls):
        yield UnifiedStreamEvent(
            type="tool_call_start",
            tool_call=call,
            tool_index=index,
            tool_arguments_complete=True,
        )
    yield UnifiedStreamEvent(
        type="done", stop_reason=response.stop_reason, usage=response.usage
    )
