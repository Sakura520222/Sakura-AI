"""Winner-specific compressed history application in the reviewer tool loop."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from backend.core.ai_protocol.models import (
    ModelCapabilitySet,
    StopReason,
    UnifiedMessage,
)
from backend.services.ai_reviewer import reviewer as reviewer_module
from backend.services.ai_reviewer.result_parser import ReviewResultParser
from backend.services.ai_reviewer.reviewer import AIReviewer
from backend.services.ai_reviewer.token_tracker import TokenTracker

VALID_REVIEW = """<SAKURA_REVIEW>
<VERSION>1</VERSION>
<SCORE>8</SCORE>
<DECISION>approve</DECISION>
<DECISION_REASON>
No blocking defects were found.
</DECISION_REASON>
<SUMMARY>
The change is safe.
</SUMMARY>
<FINDINGS>
</FINDINGS>
</SAKURA_REVIEW>"""


class _CompressingApiClient:
    def __init__(self):
        self.calls = []

    async def resolve_role_model_context(self, role):
        return "winner-model", 100_000

    async def call_with_retry(self, **kwargs):
        self.calls.append(kwargs)
        if len(self.calls) == 1:
            message = SimpleNamespace(
                content="",
                tool_calls=[
                    SimpleNamespace(
                        function=SimpleNamespace(
                            name="read_file",
                            arguments='{"file_path":"a.py"}',
                        ),
                        id="call-1",
                    )
                ],
                reasoning_content=None,
            )
            meta = SimpleNamespace(
                served_capabilities=ModelCapabilitySet(),
                effective_messages=[
                    UnifiedMessage(role="system", content="current system"),
                    UnifiedMessage(role="user", content="compressed evidence"),
                ],
            )
        else:
            message = SimpleNamespace(
                content=VALID_REVIEW,
                tool_calls=[],
                reasoning_content=None,
            )
            meta = SimpleNamespace(served_capabilities=ModelCapabilitySet())
        return SimpleNamespace(
            choices=[SimpleNamespace(message=message)],
            usage=SimpleNamespace(prompt_tokens=10, completion_tokens=20),
            meta=meta,
        )


class _FakeToolHandler:
    async def handle_tool_call(self, tool_call, repo, pr):
        return {"content": "tool result"}


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["pi", "source"])
async def test_tool_loop_applies_winner_effective_messages_before_new_turn(
    monkeypatch,
    backend,
):
    if backend == "pi" and not reviewer_module.get_platform_runtime().available():
        pytest.skip("the Pi runtime is not installed")
    if backend == "source":
        monkeypatch.setattr(
            reviewer_module,
            "get_platform_runtime",
            lambda: SimpleNamespace(available=lambda: False),
        )
    reviewer = AIReviewer.__new__(AIReviewer)
    reviewer.api_client = _CompressingApiClient()
    reviewer.result_parser = ReviewResultParser()
    reviewer.tool_handler = _FakeToolHandler()
    events = []
    incremental = {"role": "user", "content": "incremental guidance"}

    async def record_event(kind, payload):
        events.append((kind, payload))

    async def next_guidance():
        return incremental if reviewer.api_client.calls else None

    result = await reviewer._run_tool_loop(
        messages=[
            {"role": "system", "content": "old system"},
            {"role": "user", "content": "old full evidence"},
        ],
        system_prompt="current system",
        strategy="standard",
        enabled_tools=[{"type": "function", "function": {"name": "read_file"}}],
        repo=None,
        pr=None,
        tracker=TokenTracker(),
        context={},
        event_callback=record_event,
        pending_user_message_callback=next_guidance,
    )

    assert result["ai_decision"] == "approve"
    second_messages = reviewer.api_client.calls[1]["messages"]
    assert [message["content"] for message in second_messages[:2]] == [
        "current system",
        "compressed evidence",
    ]
    assert second_messages[2]["role"] == "assistant"
    assert second_messages[2]["tool_calls"][0]["id"] == "call-1"
    assert second_messages[3] == {
        "role": "tool",
        "tool_call_id": "call-1",
        "content": '{"content": "tool result"}',
    }
    assert not any(
        message.get("content") == "old full evidence" for message in second_messages
    )
    assert second_messages[4] == incremental
    request, running, tool_result, progress, guide, answer = events
    assert request[0] == "message" and request[1]["tool_calls"][0]["id"] == "call-1"
    assert running == ("tool_running", "call-1")
    assert tool_result == ("message", second_messages[3])
    assert progress[0] == "progress"
    assert progress[1]["iteration"] == 1 and progress[1]["context_source"] == "provider"
    assert guide == ("message", incremental)
    assert answer == ("message", {"role": "assistant", "content": VALID_REVIEW})


@pytest.mark.asyncio
async def test_truncated_review_response_leaves_no_tool_request_to_recover():
    class TruncatingClient(_CompressingApiClient):
        async def call_with_retry(self, **kwargs):
            response = await super().call_with_retry(**kwargs)
            if len(self.calls) == 1:
                response.stop_reason = StopReason.MAX_TOKENS
            return response

    reviewer = AIReviewer.__new__(AIReviewer)
    reviewer.api_client = TruncatingClient()
    reviewer.result_parser = ReviewResultParser()
    reviewer.tool_handler = SimpleNamespace(handle_tool_call=AsyncMock())
    events = []

    async def record_event(kind, data):
        events.append((kind, data))

    result = await reviewer._run_tool_loop(
        messages=[{"role": "user", "content": "evidence"}],
        system_prompt="system",
        strategy="standard",
        enabled_tools=[{"type": "function", "function": {"name": "read_file"}}],
        repo=None,
        pr=None,
        tracker=TokenTracker(),
        context={},
        event_callback=record_event,
    )

    reviewer.tool_handler.handle_tool_call.assert_not_awaited()
    assert result["ai_decision"] == "approve"
    assert not any(
        kind == "message" and message.get("tool_calls") for kind, message in events
    )
