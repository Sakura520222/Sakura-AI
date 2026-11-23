"""故障转移与上下文超限恢复测试 / Fallback & context-overflow recovery tests.

使用 respx/httpx MockTransport 模拟适配器响应，验证：
- 可恢复错误重试耗尽 → 跨协议回退
- 上下文超限 → 压缩恢复（需注入压缩器桩）
- 所有归一化 AI 错误 → 重试耗尽后进入故障转移
"""

import asyncio
import json
import time
from dataclasses import replace
from unittest.mock import AsyncMock

import httpx
import pytest

from backend.core.ai_protocol import registry as registry_module
from backend.core.ai_protocol.errors import (
    AIError,
    AllCandidatesFailedError,
    ReviewCancelledError,
)
from backend.core.ai_protocol.models import (
    AIErrorCategory,
    AuthScheme,
    MetadataSource,
    ModelCapabilitySet,
    ModelMetadata,
    ProtocolFamily,
    ProviderDeclaration,
    ReasoningParams,
    ResolvedModel,
    StopReason,
    UnifiedMessage,
    UnifiedResponse,
    UnifiedStreamEvent,
    UnifiedUsage,
)
from backend.core.ai_protocol.registry import resolve_endpoint
from backend.core.ai_protocol.stream_response import collect_stream_response
from backend.services.ai_reviewer import unified_client as unified_client_module
from backend.services.ai_reviewer.api_client import AIApiClient
from backend.services.ai_reviewer.unified_client import (
    FallbackConfig,
    UnifiedAIClient,
)
from backend.services.approval_review import review_action


def _candidate(
    family: ProtocolFamily,
    model_id: str,
    *,
    context_window_tokens: int = 128000,
    protocol: ProtocolFamily | str | None = None,
    account_id: str | None = None,
    credential: str = "key",
) -> ResolvedModel:
    decl = ProviderDeclaration(
        id=f"prov-{model_id}",
        label=model_id,
        family=family,
        base_url="https://example.test/v1/",
        auth_scheme=AuthScheme.BEARER,
    )
    endpoint = resolve_endpoint(decl, None)
    metadata = ModelMetadata(
        model_id=model_id,
        provider_id=decl.id,
        display_name=model_id,
        context_window_tokens=context_window_tokens,
        max_output_tokens=4096,
        capabilities=ModelCapabilitySet(),
        reasoning_params=ReasoningParams(),
        source=MetadataSource.FALLBACK,
    )
    return ResolvedModel(
        provider=decl,
        model=metadata,
        credential=credential,
        endpoint=endpoint,
        protocol=protocol,
        account_id=account_id,
    )


class _StubAdapter:
    """记录调用次数与应抛出的错误的桩适配器 / Stub adapter."""

    family = ProtocolFamily.OPENAI_COMPATIBLE

    def __init__(
        self,
        *,
        fail_categories: list[AIErrorCategory] | None = None,
        content: str = "ok",
    ):
        self._fail_categories = fail_categories or []
        self.calls = 0
        self._content = content

    async def list_models(self, *args, **kwargs):
        return []

    async def fetch_model_metadata(self, *args, **kwargs):
        return None

    async def chat(self, client, endpoint, credential, request, *, timeout=None):
        self.calls += 1
        if self.calls <= len(self._fail_categories):
            category = self._fail_categories[self.calls - 1]
            raise AIError(category, f"stub failure {category.value}")
        from backend.core.ai_protocol.models import (
            StopReason,
            UnifiedResponse,
            UnifiedUsage,
        )

        return UnifiedResponse(
            content=self._content,
            tool_calls=[],
            stop_reason=StopReason.END_TURN,
            usage=UnifiedUsage(input_tokens=5, output_tokens=3),
        )

    async def stream(self, *args, **kwargs):
        yield  # type: ignore[misc]

    def translate_error(self, status_code, body):
        return AIErrorCategory.UNKNOWN, ""

    def supports_capability(self, capability):
        return True

    def build_headers(self, credential, endpoint):
        return {}


@pytest.mark.parametrize("buffered", [False, True])
@pytest.mark.asyncio
async def test_stream_tools_preserve_identity_and_arguments_across_transport(buffered):
    function = {"name": "github_issue", "parameters": {"type": "object"}}
    call = {"id": "call_1", "type": "function"}

    def respond(request):
        body = json.loads(request.content)
        assert body["stream"] is True
        assert body["tools"] == [
            {"type": "function", "function": function | {"description": ""}}
        ]
        if buffered:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": "Checking the issue.",
                                "tool_calls": [
                                    call
                                    | {
                                        "function": {
                                            "name": "github_issue",
                                            "arguments": '{"number":12}',
                                        }
                                    }
                                ],
                            },
                            "finish_reason": "tool_calls",
                        }
                    ]
                },
            )
        chunks = [
            {"choices": [{"delta": {"content": "Checking "}}]},
            {
                "choices": [
                    {
                        "delta": {
                            "content": "the issue.",
                            "tool_calls": [
                                call
                                | {
                                    "index": 0,
                                    "function": {
                                        "name": "github_issue",
                                        "arguments": '{"number":',
                                    },
                                },
                            ],
                        }
                    }
                ]
            },
            {
                "choices": [
                    {
                        "delta": {
                            "tool_calls": [
                                {"index": 0, "function": {"arguments": "12}"}},
                            ]
                        },
                        "finish_reason": "tool_calls",
                    }
                ]
            },
        ]
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            text="".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks)
            + "data: [DONE]\n\n",
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as transport:
        client = UnifiedAIClient(http_client=transport)
        events = client.stream_with_retry(
            [_candidate(ProtocolFamily.OPENAI_COMPATIBLE, "stream-tools")],
            [{"role": "user", "content": "Look up an issue"}],
            tools=[{"type": "function", "function": function}],
        )
        response = await collect_stream_response(events)
    assert response.content == "Checking the issue."
    assert response.stop_reason is StopReason.TOOL_USE
    assert [
        (item.id, item.name, json.loads(item.arguments)) for item in response.tool_calls
    ] == [
        ("call_1", "github_issue", {"number": 12}),
    ]


@pytest.mark.asyncio
async def test_effective_protocol_selects_chat_stream_and_discovery_adapters(
    monkeypatch,
):
    """账号协议覆盖 provider 默认族时，所有发送/发现入口都应使用覆盖族。"""
    adapter = _StubAdapter(content="protocol-aware")
    seen_families: list[ProtocolFamily] = []

    from backend.core.ai_protocol import registry as reg

    def fake_get_adapter(family):
        seen_families.append(family)
        return adapter

    monkeypatch.setattr(reg, "get_adapter", fake_get_adapter)
    candidate = _candidate(
        ProtocolFamily.OPENAI_COMPATIBLE,
        "protocol-aware",
        protocol=ProtocolFamily.ANTHROPIC_NATIVE,
    )
    client = UnifiedAIClient(
        fallback_config=FallbackConfig(max_retries=1),
    )

    response = await client.call_with_retry(
        [candidate],
        [UnifiedMessage(role="user", content="hello")],
        model="protocol-aware",
        role="main",
    )
    events = [
        event
        async for event in client.stream_with_retry(
            [candidate],
            [UnifiedMessage(role="user", content="hello")],
            model="protocol-aware",
            role="main",
        )
    ]
    assert response.content == "protocol-aware"
    assert events == [None]
    await client.discover_models(candidate)
    await client.fetch_model_metadata(candidate, "protocol-aware")
    assert seen_families == [
        ProtocolFamily.ANTHROPIC_NATIVE,
        ProtocolFamily.ANTHROPIC_NATIVE,
        ProtocolFamily.ANTHROPIC_NATIVE,
        ProtocolFamily.ANTHROPIC_NATIVE,
    ]
    await client.aclose()


class _LaneObserver:
    def __init__(
        self,
        name: str,
        *,
        first_call_entered: asyncio.Event | None = None,
        release_first_call: asyncio.Event | None = None,
        fail_first: bool = False,
    ) -> None:
        self.name = name
        self.context = None
        self.calls: list[str] = []
        self.last_attempt_id: int | None = None
        self._first_call_entered = first_call_entered
        self._release_first_call = release_first_call
        self._fail_first = fail_first

    async def send_chat(
        self,
        _adapter,
        _client,
        _candidate,
        _request,
        *,
        logical_call_id,
        **_kwargs,
    ):
        self.calls.append(logical_call_id)
        if len(self.calls) == 1 and self._first_call_entered is not None:
            self._first_call_entered.set()
        if len(self.calls) == 1 and self._release_first_call is not None:
            await self._release_first_call.wait()
        if len(self.calls) == 1 and self._fail_first:
            raise AIError(AIErrorCategory.RATE_LIMITED, "retry this lane")
        self.last_attempt_id = len(self.calls)
        return (
            UnifiedResponse(
                content=self.name,
                tool_calls=[],
                stop_reason=StopReason.END_TURN,
                usage=UnifiedUsage(input_tokens=1, output_tokens=1),
            ),
            self.last_attempt_id,
        )


def _install_stub(monkeypatch, family, stub):
    from backend.core.ai_protocol import registry as reg

    monkeypatch.setitem(reg._DEFAULT_CHAT_PATHS, family, "chat/completions")
    monkeypatch.setattr(reg, "get_adapter", lambda f: stub)


@pytest.mark.asyncio
async def test_successful_logical_call_records_provider_usage_once(monkeypatch):
    adapter = _StubAdapter(content="accounted")
    _install_stub(monkeypatch, ProtocolFamily.OPENAI_COMPATIBLE, adapter)
    candidate = _candidate(ProtocolFamily.OPENAI_COMPATIBLE, "usage-model")
    recorder = AsyncMock()
    client = UnifiedAIClient(
        fallback_config=FallbackConfig(max_retries=1),
        usage_recorder=recorder,
    )

    response = await client.call_with_retry(
        [candidate],
        [UnifiedMessage(role="user", content="count me")],
        model="",
        role="summary",
        logical_call_factory=lambda: "usage-call",
    )

    assert response.content == "accounted"
    recorder.assert_awaited_once()
    kwargs = recorder.await_args.kwargs
    assert kwargs["logical_call_id"] == "usage-call"
    assert kwargs["call_kind"] == "chat"
    assert kwargs["role"] == "summary"
    assert kwargs["candidate"] is candidate
    assert kwargs["usage"] is response.usage
    await client.aclose()


@pytest.mark.asyncio
async def test_per_call_observer_does_not_leak_into_later_unobserved_call(monkeypatch):
    adapter = _StubAdapter(content="direct")
    _install_stub(monkeypatch, ProtocolFamily.OPENAI_COMPATIBLE, adapter)
    candidate = _candidate(ProtocolFamily.OPENAI_COMPATIBLE, "isolated")
    observer = _LaneObserver("observed")
    client = UnifiedAIClient(
        fallback_config=FallbackConfig(max_retries=1),
    )

    observed = await client.call_with_retry(
        [candidate],
        [UnifiedMessage(role="user", content="first")],
        model="",
        role="main",
        context=object(),
        observer=observer,
        logical_call_factory=lambda: "observed-call",
    )
    direct = await client.call_with_retry(
        [candidate],
        [UnifiedMessage(role="user", content="second")],
        model="",
        role="summary",
        logical_call_factory=lambda: "direct-call",
    )

    assert observed.content == "observed"
    assert direct.content == "direct"
    assert observer.calls == ["observed-call"]
    assert adapter.calls == 1
    await client.aclose()


@pytest.mark.asyncio
async def test_concurrent_retry_keeps_each_call_on_its_own_observer(monkeypatch):
    adapter = _StubAdapter()
    _install_stub(monkeypatch, ProtocolFamily.OPENAI_COMPATIBLE, adapter)
    candidate = _candidate(ProtocolFamily.OPENAI_COMPATIBLE, "concurrent")
    first_entered = asyncio.Event()
    release_first = asyncio.Event()
    observer_a = _LaneObserver(
        "lane-a",
        first_call_entered=first_entered,
        release_first_call=release_first,
        fail_first=True,
    )
    observer_b = _LaneObserver("lane-b")
    client = UnifiedAIClient(
        fallback_config=FallbackConfig(
            max_retries=2,
            initial_retry_delay=0,
            inactivity_timeout=10,
        )
    )

    task_a = asyncio.create_task(
        client.call_with_retry(
            [candidate],
            [UnifiedMessage(role="user", content="a")],
            model="",
            role="main",
            context=object(),
            observer=observer_a,
            logical_call_factory=lambda: "call-a",
        )
    )
    await first_entered.wait()
    response_b = await client.call_with_retry(
        [candidate],
        [UnifiedMessage(role="user", content="b")],
        model="",
        role="main",
        context=object(),
        observer=observer_b,
        logical_call_factory=lambda: "call-b",
    )
    release_first.set()
    response_a = await task_a

    assert response_a.content == "lane-a"
    assert response_b.content == "lane-b"
    assert observer_a.calls == ["call-a", "call-a"]
    assert observer_b.calls == ["call-b"]
    await client.aclose()


@pytest.mark.asyncio
async def test_recoverable_failure_exhausts_then_falls_back(monkeypatch):
    # 候选 1 初次请求 + 3 次失败后重试 → 重试耗尽 → 候选 2 成功
    primary_stub = _StubAdapter(
        fail_categories=[
            AIErrorCategory.RATE_LIMITED,
            AIErrorCategory.RATE_LIMITED,
            AIErrorCategory.RATE_LIMITED,
            AIErrorCategory.RATE_LIMITED,
        ]
    )
    fallback_stub = _StubAdapter(content="fallback")

    def _adapter_for(family):
        if family == ProtocolFamily.OPENAI_COMPATIBLE:
            # 两个候选都是 openai-compatible；用 id 区分
            return primary_stub  # 仅作为默认；实际测试用 monkeypatch 切换
        return fallback_stub

    # 简化：直接让 get_adapter 按候选 provider id 返回不同桩
    from backend.core.ai_protocol import registry as reg

    def fake_get_adapter(family):
        return (
            primary_stub
            if family == ProtocolFamily.OPENAI_COMPATIBLE
            else fallback_stub
        )

    monkeypatch.setattr(reg, "get_adapter", fake_get_adapter)

    client = UnifiedAIClient(
        fallback_config=FallbackConfig(
            enabled=True,
            max_candidates=2,
            max_retries=3,
            inactivity_timeout=10,
            initial_retry_delay=0,
        )
    )

    primary = _candidate(ProtocolFamily.OPENAI_COMPATIBLE, "primary")
    fallback = _candidate(ProtocolFamily.ANTHROPIC_NATIVE, "fallback")

    # 两个候选用不同协议族 → fake_get_adapter 返回不同桩
    response = await client.call_with_retry(
        [primary, fallback],
        [UnifiedMessage(role="user", content="hi")],
        model="primary",
        role="main",
    )
    assert response.content == "fallback"
    assert primary_stub.calls == 4
    assert response.meta.served_by.endswith("/fallback")
    await client.aclose()


class _NonJsonThenSuccessAdapter(_StubAdapter):
    """首个候选返回非 JSON 协议错误，验证统一客户端继续回退。"""

    async def chat(self, client, endpoint, credential, request, *, timeout=None):
        self.calls += 1
        if self.calls <= len(self._fail_categories):
            raise AIError(
                self._fail_categories[self.calls - 1],
                "响应不是有效 JSON",
                status_code=200,
                provider=endpoint.base_url,
                model=request.model,
            )
        return await super().chat(
            client, endpoint, credential, request, timeout=timeout
        )


@pytest.mark.asyncio
async def test_non_json_response_exhausts_then_falls_back(monkeypatch):
    """非 JSON 的 2xx 响应属于可恢复错误，重试后必须切换备用模型。"""
    primary_stub = _NonJsonThenSuccessAdapter(
        fail_categories=[AIErrorCategory.UNKNOWN, AIErrorCategory.UNKNOWN],
    )
    fallback_stub = _StubAdapter(content="fallback")

    from backend.core.ai_protocol import registry as reg

    monkeypatch.setattr(
        reg,
        "get_adapter",
        lambda family: (
            primary_stub
            if family == ProtocolFamily.OPENAI_COMPATIBLE
            else fallback_stub
        ),
    )

    client = UnifiedAIClient(
        fallback_config=FallbackConfig(
            enabled=True,
            max_candidates=2,
            max_retries=1,
            inactivity_timeout=10,
            initial_retry_delay=0,
        )
    )
    primary = _candidate(ProtocolFamily.OPENAI_COMPATIBLE, "primary")
    fallback = _candidate(ProtocolFamily.ANTHROPIC_NATIVE, "fallback")

    response = await client.call_with_retry(
        [primary, fallback],
        [UnifiedMessage(role="user", content="hi")],
        model="primary",
        role="main",
    )

    assert response.content == "fallback"
    assert primary_stub.calls == 2
    assert fallback_stub.calls == 1
    await client.aclose()


@pytest.mark.asyncio
async def test_bad_request_retries_then_falls_back(monkeypatch):
    """请求参数错误不得重复发送同一 candidate，但可以尝试备用协议。"""
    primary_stub = _StubAdapter(
        fail_categories=[AIErrorCategory.BAD_REQUEST, AIErrorCategory.BAD_REQUEST]
    )
    fallback_stub = _StubAdapter(content="fallback")

    from backend.core.ai_protocol import registry as reg

    monkeypatch.setattr(
        reg,
        "get_adapter",
        lambda family: (
            primary_stub
            if family == ProtocolFamily.OPENAI_COMPATIBLE
            else fallback_stub
        ),
    )

    client = UnifiedAIClient(
        fallback_config=FallbackConfig(
            enabled=True,
            max_candidates=2,
            max_retries=1,
            inactivity_timeout=10,
            initial_retry_delay=0,
        )
    )
    primary = _candidate(ProtocolFamily.OPENAI_COMPATIBLE, "primary")
    fallback = _candidate(ProtocolFamily.ANTHROPIC_NATIVE, "fallback")

    response = await client.call_with_retry(
        [primary, fallback],
        [UnifiedMessage(role="user", content="hi")],
        model="primary",
        role="main",
    )

    assert response.content == "fallback"
    assert primary_stub.calls == 1
    assert fallback_stub.calls == 1
    await client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "category",
    [
        AIErrorCategory.AUTH_INVALID,
        AIErrorCategory.PERMISSION_DENIED,
        AIErrorCategory.MODEL_NOT_FOUND,
    ],
)
async def test_identity_or_model_error_fails_over_without_retry(monkeypatch, category):
    """认证、权限和模型不存在错误直接切换候选，不重试当前候选。"""
    primary_stub = _StubAdapter(fail_categories=[category])
    fallback_stub = _StubAdapter(content="fallback")

    from backend.core.ai_protocol import registry as reg

    monkeypatch.setattr(
        reg,
        "get_adapter",
        lambda family: (
            primary_stub
            if family == ProtocolFamily.OPENAI_COMPATIBLE
            else fallback_stub
        ),
    )

    client = UnifiedAIClient(
        fallback_config=FallbackConfig(
            enabled=True,
            max_candidates=2,
            max_retries=3,
            inactivity_timeout=10,
            initial_retry_delay=0,
        )
    )
    primary = _candidate(ProtocolFamily.OPENAI_COMPATIBLE, "primary")
    fallback = _candidate(ProtocolFamily.ANTHROPIC_NATIVE, "fallback")

    response = await client.call_with_retry(
        [primary, fallback],
        [UnifiedMessage(role="user", content="hi")],
        model="primary",
        role="main",
    )

    assert response.content == "fallback"
    assert primary_stub.calls == 1
    assert fallback_stub.calls == 1
    await client.aclose()


def test_fallback_only_categories_are_not_retryable():
    """确定性候选错误只允许故障转移，不允许重试当前候选。"""
    for category in (
        AIErrorCategory.AUTH_INVALID,
        AIErrorCategory.PERMISSION_DENIED,
        AIErrorCategory.MODEL_NOT_FOUND,
        AIErrorCategory.BAD_REQUEST,
        AIErrorCategory.REFUSAL,
    ):
        error = AIError(category, "stub failure")
        assert not error.is_terminal
        assert error.is_fallback_only
        assert not error.is_retryable


def test_other_ai_error_categories_are_retryable_and_non_terminal():
    """明确瞬时/未知错误允许有限重试，且不会阻断故障转移。"""
    fallback_only = {
        AIErrorCategory.AUTH_INVALID,
        AIErrorCategory.PERMISSION_DENIED,
        AIErrorCategory.MODEL_NOT_FOUND,
        AIErrorCategory.BAD_REQUEST,
        AIErrorCategory.REFUSAL,
        # 上下文和空响应由上层恢复路径处理，不重复相同 payload。
        AIErrorCategory.CONTEXT_OVERFLOW,
        AIErrorCategory.EMPTY_RESPONSE,
    }
    for category in set(AIErrorCategory) - fallback_only:
        error = AIError(category, "stub failure")
        assert not error.is_terminal
        assert not error.is_fallback_only
        assert error.is_retryable


@pytest.mark.asyncio
async def test_empty_chain_raises_all_candidates_failed():
    client = UnifiedAIClient(
        fallback_config=FallbackConfig(enabled=True, max_candidates=3, max_retries=1)
    )
    with pytest.raises(AllCandidatesFailedError):
        await client.call_with_retry(
            [],
            [UnifiedMessage(role="user", content="hi")],
            model="any",
            role="main",
        )
    await client.aclose()


class _ModelRoutingAdapter(_StubAdapter):
    """按 request.model 路由到不同子桩，并记录调用顺序 / Route + record call order."""

    def __init__(self, behaviors: dict[str, _StubAdapter]):
        super().__init__()
        self._behaviors = behaviors
        self.call_models: list[str] = []

    async def chat(self, client, endpoint, credential, request, *, timeout=None):
        self.call_models.append(request.model)
        delegate = self._behaviors[request.model]
        return await delegate.chat(
            client, endpoint, credential, request, timeout=timeout
        )


def _install_router(monkeypatch, router):
    from backend.core.ai_protocol import registry as reg

    monkeypatch.setattr(reg, "get_adapter", lambda _family: router)


@pytest.mark.asyncio
async def test_sticky_candidate_promotes_last_successful(monkeypatch):
    """第 1 轮 primary 失败 → secondary 成功；第 2 轮应优先调用 secondary."""
    primary = _StubAdapter(fail_categories=[AIErrorCategory.RATE_LIMITED] * 5)
    secondary = _StubAdapter(content="ok")
    router = _ModelRoutingAdapter({"primary": primary, "secondary": secondary})
    _install_router(monkeypatch, router)

    client = UnifiedAIClient(
        fallback_config=FallbackConfig(
            enabled=True,
            max_candidates=2,
            max_retries=2,
            inactivity_timeout=10,
            initial_retry_delay=0,
            sticky_candidate=True,
        )
    )
    candidates = [
        _candidate(ProtocolFamily.OPENAI_COMPATIBLE, "primary"),
        _candidate(ProtocolFamily.OPENAI_COMPATIBLE, "secondary"),
    ]

    r1 = await client.call_with_retry(
        candidates,
        [UnifiedMessage(role="user", content="hi")],
        model="primary",
        role="main",
    )
    assert r1.content == "ok"
    # 第 1 轮从首选 primary 开始
    assert router.call_models[0] == "primary"
    assert "secondary" in router.call_models

    # 第 2 轮 sticky：应优先调用上次成功的 secondary
    router.call_models.clear()
    secondary.calls = 0
    r2 = await client.call_with_retry(
        candidates,
        [UnifiedMessage(role="user", content="hi")],
        model="primary",
        role="main",
    )
    assert r2.content == "ok"
    assert router.call_models[0] == "secondary"
    await client.aclose()


@pytest.mark.asyncio
async def test_zero_max_retries_sends_one_chat_and_stream_attempt_then_falls_back(
    monkeypatch,
):
    """max_retries=0 means one initial request, for both chat and stream paths."""

    class _StreamAdapter(_StubAdapter):
        def __init__(self, *, fail_first: bool = False, content: str = "ok"):
            super().__init__(content=content)
            self._fail_first = fail_first

        async def stream(self, *args, **kwargs):
            self.calls += 1
            if self._fail_first:
                raise AIError(AIErrorCategory.SERVER_ERROR, "stream failed")
            yield UnifiedStreamEvent(type="text_delta", text=self._content)
            yield UnifiedStreamEvent(type="done")

    primary_chat = _StubAdapter(fail_categories=[AIErrorCategory.SERVER_ERROR])
    fallback_chat = _StubAdapter(content="chat-fallback")
    primary_stream = _StreamAdapter(fail_first=True)
    fallback_stream = _StreamAdapter(content="stream-fallback")
    call_mode = "chat"

    def fake_get_adapter(family):
        if family == ProtocolFamily.OPENAI_COMPATIBLE:
            return primary_chat if call_mode == "chat" else primary_stream
        return fallback_chat if call_mode == "chat" else fallback_stream

    monkeypatch.setattr(registry_module, "get_adapter", fake_get_adapter)
    client = UnifiedAIClient(
        fallback_config=FallbackConfig(
            enabled=True,
            max_candidates=2,
            max_retries=0,
            inactivity_timeout=10,
            initial_retry_delay=0,
        )
    )
    candidates = [
        _candidate(ProtocolFamily.OPENAI_COMPATIBLE, "primary"),
        _candidate(ProtocolFamily.ANTHROPIC_NATIVE, "fallback"),
    ]

    response = await client.call_with_retry(
        candidates,
        [UnifiedMessage(role="user", content="hello")],
        model="primary",
        role="main",
    )
    assert response.content == "chat-fallback"
    assert primary_chat.calls == 1
    assert fallback_chat.calls == 1

    call_mode = "stream"
    events = [
        event
        async for event in client.stream_with_retry(
            candidates,
            [UnifiedMessage(role="user", content="hello")],
            model="primary",
            role="stream",
        )
    ]
    assert [event.text for event in events if event.type == "text_delta"] == [
        "stream-fallback"
    ]
    assert primary_stream.calls == 1
    assert fallback_stream.calls == 1
    await client.aclose()


class _SlowFailStreamAdapter:
    def __init__(self, delay: float = 0.05):
        self.delay = delay
        self.calls = 0
        self.closed = 0

    async def stream(self, *_args, **_kwargs):
        self.calls += 1
        try:
            await asyncio.sleep(self.delay)
            raise AIError(AIErrorCategory.SERVER_ERROR, "slow stream failure")
        finally:
            self.closed += 1
        if False:  # pragma: no cover - keeps this method an async generator
            yield None


class _HangingStreamAdapter:
    def __init__(self):
        self.calls = 0
        self.closed = 0
        self.started = asyncio.Event()

    async def stream(self, *_args, **_kwargs):
        self.calls += 1
        self.started.set()
        try:
            while True:
                await asyncio.sleep(1)
                yield UnifiedStreamEvent(type="text_delta", text="never")
        finally:
            self.closed += 1


class _DelayedSuccessStreamAdapter:
    def __init__(self, delay: float = 0.01):
        self.delay = delay

    async def stream(self, *_args, **_kwargs):
        await asyncio.sleep(self.delay)
        yield UnifiedStreamEvent(type="text_delta", text="ok")
        yield UnifiedStreamEvent(type="done")


@pytest.mark.asyncio
async def test_stream_retries_and_fallback_do_not_share_a_wall_clock_budget(monkeypatch):
    """Adapter failures can consume their configured retry and fallback slots."""
    primary = _SlowFailStreamAdapter()
    fallback = _SlowFailStreamAdapter()
    monkeypatch.setattr(
        registry_module,
        "get_adapter",
        lambda family: (
            primary if family == ProtocolFamily.OPENAI_COMPATIBLE else fallback
        ),
    )
    client = UnifiedAIClient(
        fallback_config=FallbackConfig(
            enabled=True,
            max_candidates=2,
            max_retries=1,
            inactivity_timeout=0.01,
            initial_retry_delay=0,
        )
    )
    candidates = [
        _candidate(ProtocolFamily.OPENAI_COMPATIBLE, "primary"),
        _candidate(ProtocolFamily.ANTHROPIC_NATIVE, "fallback"),
    ]

    with pytest.raises(AllCandidatesFailedError):
        async for _event in client.stream_with_retry(
            candidates,
            [UnifiedMessage(role="user", content="hello")],
            role="main",
        ):
            pass

    assert primary.calls == 2
    assert primary.closed == 2
    assert fallback.calls == 2
    assert fallback.closed == 2
    await client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("via_approval", [False, True])
async def test_explicit_cancel_event_closes_hanging_provider_stream(
    monkeypatch, via_approval
):
    hanging = _HangingStreamAdapter()
    monkeypatch.setattr(registry_module, "get_adapter", lambda _family: hanging)
    client = UnifiedAIClient(fallback_config=FallbackConfig(max_retries=0))
    cancel = asyncio.Event()
    candidates = [_candidate(ProtocolFamily.OPENAI_COMPATIBLE, "hanging")]

    async def consume():
        if via_approval:
            facade = AIApiClient()
            monkeypatch.setattr(facade, "_get_unified_client", lambda: client)
            await review_action(
                facade,
                action_id="cancel-workspace-approval",
                repository="owner/repo",
                name="write_file",
                arguments={"file_path": "README.md"},
                user_requests=["Update the README."],
                candidates=candidates,
                role="agent_team",
                cancel_event=cancel,
            )
            return
        async for _ in client.stream_with_retry(
            candidates,
            [UnifiedMessage(role="user", content="hello")],
            role="main",
            cancel_event=cancel,
        ):
            pass

    task = asyncio.create_task(consume())
    try:
        await asyncio.wait_for(hanging.started.wait(), timeout=2)
        cancel.set()
        with pytest.raises(ReviewCancelledError):
            await asyncio.wait_for(task, timeout=2)
        assert hanging.calls == 1
        assert hanging.closed == 1
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await client.aclose()


@pytest.mark.asyncio
async def test_retry_backoff_is_not_limited_by_read_inactivity(monkeypatch):
    failing = _SlowFailStreamAdapter(delay=0)
    monkeypatch.setattr(registry_module, "get_adapter", lambda _family: failing)
    client = UnifiedAIClient(
        fallback_config=FallbackConfig(
            enabled=True,
            max_candidates=1,
            max_retries=1,
            inactivity_timeout=0.01,
            initial_retry_delay=0.02,
        )
    )

    with pytest.raises(AllCandidatesFailedError):
        async for _event in client.stream_with_retry(
            [_candidate(ProtocolFamily.OPENAI_COMPATIBLE, "backoff")],
            [UnifiedMessage(role="user", content="hello")],
            role="main",
        ):
            pass

    assert failing.calls == 2
    await client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("request_timeout", [None, 0, -1])
async def test_stream_non_positive_request_timeout_keeps_legacy_adapter_behavior(
    monkeypatch, request_timeout
):
    adapter = _DelayedSuccessStreamAdapter(delay=0.01)
    monkeypatch.setattr(registry_module, "get_adapter", lambda _family: adapter)
    client = UnifiedAIClient(
        fallback_config=FallbackConfig(
            enabled=True,
            max_candidates=1,
            max_retries=0,
            inactivity_timeout=0.1,
        )
    )

    events = [
        event
        async for event in client.stream_with_retry(
            [_candidate(ProtocolFamily.OPENAI_COMPATIBLE, "request-timeout")],
            [UnifiedMessage(role="user", content="hello")],
            role="main",
            timeout=request_timeout,
        )
    ]
    assert [event.type for event in events] == ["text_delta", "done"]
    await client.aclose()


@pytest.mark.asyncio
async def test_stream_task_cancellation_closes_hanging_attempt(monkeypatch):
    hanging = _HangingStreamAdapter()
    monkeypatch.setattr(registry_module, "get_adapter", lambda _family: hanging)
    client = UnifiedAIClient(
        fallback_config=FallbackConfig(
            enabled=True,
            max_candidates=1,
            max_retries=0,
            inactivity_timeout=1,
        )
    )

    async def consume():
        async for _event in client.stream_with_retry(
            [_candidate(ProtocolFamily.OPENAI_COMPATIBLE, "cancel")],
            [UnifiedMessage(role="user", content="hello")],
            role="main",
        ):
            pass

    task = asyncio.create_task(consume())
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert hanging.closed == 1
    await client.aclose()


@pytest.mark.asyncio
async def test_sticky_identity_distinguishes_same_provider_model_accounts(monkeypatch):
    """Two accounts with the same provider/model must not share sticky state."""

    class _AccountRouter:
        def __init__(self):
            self.calls: list[str] = []

        async def chat(self, _client, _endpoint, credential, _request, *, timeout=None):
            self.calls.append(credential)
            if credential == "account-a-secret":
                raise AIError(AIErrorCategory.SERVER_ERROR, "account A failed")
            return UnifiedResponse(
                content="account-b",
                tool_calls=[],
                stop_reason=StopReason.END_TURN,
                usage=UnifiedUsage(input_tokens=1, output_tokens=1),
            )

    router = _AccountRouter()
    _install_router(monkeypatch, router)
    client = UnifiedAIClient(
        fallback_config=FallbackConfig(
            enabled=True,
            max_candidates=2,
            max_retries=0,
            inactivity_timeout=10,
            initial_retry_delay=0,
            sticky_candidate=True,
        )
    )
    candidates = [
        _candidate(
            ProtocolFamily.OPENAI_COMPATIBLE,
            "same-model",
            account_id="account-a",
            credential="account-a-secret",
        ),
        _candidate(
            ProtocolFamily.OPENAI_COMPATIBLE,
            "same-model",
            account_id="account-b",
            credential="account-b-secret",
        ),
    ]

    first = await client.call_with_retry(
        candidates,
        [UnifiedMessage(role="user", content="hello")],
        model="same-model",
        role="main",
    )
    assert first.content == "account-b"
    assert router.calls == ["account-a-secret", "account-b-secret"]
    assert "account-a-secret" not in client._last_successful["main"]
    assert "account-b-secret" not in client._last_successful["main"]

    router.calls.clear()
    second = await client.call_with_retry(
        candidates,
        [UnifiedMessage(role="user", content="again")],
        model="same-model",
        role="main",
    )
    assert second.content == "account-b"
    assert router.calls == ["account-b-secret"]
    await client.aclose()


def test_legacy_sticky_identity_is_credential_free():
    candidate = _candidate(
        ProtocolFamily.OPENAI_COMPATIBLE,
        "same-model",
        credential="super-secret-api-key",
    )

    assert candidate.sticky_identity.startswith("legacy:")
    assert "super-secret-api-key" not in candidate.sticky_identity

    safe_endpoint = replace(
        candidate.endpoint,
        base_url="https://example.test/v1/",
        extra_headers={},
    )
    unsafe_endpoint = replace(
        candidate.endpoint,
        base_url="https://user:password@example.test/v1/?api_key=secret",
        extra_headers={"Authorization": "Bearer secret"},
    )
    assert (
        replace(candidate, endpoint=safe_endpoint).sticky_identity
        == replace(
            candidate,
            endpoint=unsafe_endpoint,
        ).sticky_identity
    )


@pytest.mark.asyncio
async def test_logs_selected_and_successful_fallback_candidate(monkeypatch):
    """调用日志必须记录实际候选，才能关联 Issue/记忆合并与故障转移结果。"""

    class _LogRecorder:
        def __init__(self):
            self.info_messages: list[str] = []

        def info(self, message, *args, **kwargs):
            self.info_messages.append(message.format(*args))

        def warning(self, *args, **kwargs):
            pass

    primary = _StubAdapter(
        fail_categories=[AIErrorCategory.SERVER_ERROR, AIErrorCategory.SERVER_ERROR]
    )
    fallback = _StubAdapter(content="fallback")
    router = _ModelRoutingAdapter({"primary": primary, "fallback": fallback})
    _install_router(monkeypatch, router)
    recorder = _LogRecorder()
    monkeypatch.setattr(unified_client_module, "logger", recorder)

    client = UnifiedAIClient(
        fallback_config=FallbackConfig(
            enabled=True,
            max_candidates=2,
            max_retries=1,
            inactivity_timeout=10,
            initial_retry_delay=0,
        )
    )
    candidates = [
        _candidate(ProtocolFamily.OPENAI_COMPATIBLE, "primary"),
        _candidate(ProtocolFamily.OPENAI_COMPATIBLE, "fallback"),
    ]

    response = await client.call_with_retry(
        candidates,
        [UnifiedMessage(role="user", content="hi")],
        model="primary",
        role="summary",
    )

    assert response.content == "fallback"
    assert any(
        "AI 调用候选 [1/2]: role=summary provider=prov-primary model=primary" == message
        for message in recorder.info_messages
    )
    assert any(
        "AI 调用候选 [2/2]: role=summary provider=prov-fallback model=fallback"
        == message
        for message in recorder.info_messages
    )
    assert any(
        "AI 调用成功 [2/2]: role=summary served_by=prov-fallback/fallback" == message
        for message in recorder.info_messages
    )
    await client.aclose()


@pytest.mark.asyncio
async def test_sticky_candidate_disabled_keeps_original_order(monkeypatch):
    """sticky_candidate=False 时第 2 轮仍从首选 primary 开始（不读取记忆）."""
    primary = _StubAdapter(fail_categories=[AIErrorCategory.RATE_LIMITED] * 5)
    secondary = _StubAdapter(content="ok-secondary")
    router = _ModelRoutingAdapter({"primary": primary, "secondary": secondary})
    _install_router(monkeypatch, router)

    client = UnifiedAIClient(
        fallback_config=FallbackConfig(
            enabled=True,
            max_candidates=2,
            max_retries=1,
            inactivity_timeout=10,
            initial_retry_delay=0,
            sticky_candidate=False,
        )
    )
    candidates = [
        _candidate(ProtocolFamily.OPENAI_COMPATIBLE, "primary"),
        _candidate(ProtocolFamily.OPENAI_COMPATIBLE, "secondary"),
    ]

    # 第 1 轮：primary 失败 → secondary 成功
    r1 = await client.call_with_retry(
        candidates,
        [UnifiedMessage(role="user", content="hi")],
        model="primary",
        role="main",
    )
    assert r1.content == "ok-secondary"
    assert "secondary" in router.call_models

    # 关闭 sticky 后第 2 轮仍从 primary 开始（不读取 _last_successful）
    router.call_models.clear()
    await client.call_with_retry(
        candidates,
        [UnifiedMessage(role="user", content="hi")],
        model="primary",
        role="main",
    )
    assert router.call_models[0] == "primary"
    await client.aclose()


@pytest.mark.asyncio
async def test_cancel_event_aborts_backoff(monkeypatch):
    """退避等待期间 set cancel_event → 立即抛 ReviewCancelledError."""
    import asyncio

    from backend.core.ai_protocol.errors import ReviewCancelledError

    # 单候选持续失败，触发退避
    stub = _StubAdapter(fail_categories=[AIErrorCategory.SERVER_ERROR] * 10)
    from backend.core.ai_protocol import registry as reg

    monkeypatch.setattr(reg, "get_adapter", lambda _f: stub)

    client = UnifiedAIClient(
        fallback_config=FallbackConfig(
            enabled=True,
            max_candidates=1,
            max_retries=5,
            inactivity_timeout=30,
            initial_retry_delay=2.0,
        )
    )
    cancel_event = asyncio.Event()
    cancelled_at: float | None = None
    candidate = _candidate(ProtocolFamily.OPENAI_COMPATIBLE, "x")

    # 0.1s 后触发取消（远小于 2.0s 退避）
    async def _cancel_soon():
        nonlocal cancelled_at
        await asyncio.sleep(0.1)
        cancelled_at = time.monotonic()
        cancel_event.set()

    asyncio.create_task(_cancel_soon())

    with pytest.raises(ReviewCancelledError):
        await client.call_with_retry(
            [candidate],
            [UnifiedMessage(role="user", content="hi")],
            model="x",
            role="main",
            cancel_event=cancel_event,
        )
    assert cancelled_at is not None
    cancel_latency = time.monotonic() - cancelled_at
    # 取消触发后应在 1s 内返回（退避 2s 被 event 抢占）。
    # 以 event 设置时刻计时，避免测试进程调度延迟干扰断言。
    assert cancel_latency < 1.0, f"取消响应过慢: {cancel_latency:.2f}s"
    assert client._logical_attempt_counts == {}
    await client.aclose()


def test_unified_response_meta_exposes_context_window_tokens():
    """响应元数据应携带 winner 上下文窗口，默认 None（未命中候选时）。

    Issue 分析的 safe_context 需按实际服务的模型窗口计算，而不是角色首选。
    UnifiedResponseMeta 必须暴露该字段供调用方读取。
    """
    from backend.core.ai_protocol.models import UnifiedResponseMeta

    meta = UnifiedResponseMeta()
    assert meta.context_window_tokens is None


@pytest.mark.asyncio
async def test_call_with_retry_records_winner_context_window(monkeypatch):
    """fallback 到非首选候选时，响应 meta 应记录 winner 的上下文窗口。

    Issue 分析的 safe_context 必须按实际服务模型而非角色首选计算：primary(258K)
    失败后 fallback 到 1M 窗口的候选，response.meta.context_window_tokens 必须是
    1M，否则调用方只能拿到首选的 258K，导致上下文预算被低估、过早触发告警。
    """
    primary = _StubAdapter(
        fail_categories=[AIErrorCategory.SERVER_ERROR, AIErrorCategory.SERVER_ERROR]
    )
    fallback = _StubAdapter(content="ok")
    router = _ModelRoutingAdapter({"primary": primary, "fallback": fallback})
    _install_router(monkeypatch, router)

    client = UnifiedAIClient(
        fallback_config=FallbackConfig(
            enabled=True,
            max_candidates=2,
            max_retries=1,
            inactivity_timeout=10,
            initial_retry_delay=0,
        )
    )
    candidates = [
        _candidate(
            ProtocolFamily.OPENAI_COMPATIBLE,
            "primary",
            context_window_tokens=258000,
        ),
        _candidate(
            ProtocolFamily.OPENAI_COMPATIBLE,
            "fallback",
            context_window_tokens=1000000,
        ),
    ]

    response = await client.call_with_retry(
        candidates,
        [UnifiedMessage(role="user", content="hi")],
        model="primary",
        role="main",
    )

    assert response.content == "ok"
    assert response.meta.served_by == "prov-fallback/fallback"
    assert response.meta.context_window_tokens == 1000000
    await client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_default_fallback_tries_the_entire_configured_chain(monkeypatch, stream):
    adapters = {
        f"model-{index}": _StubAdapter(
            fail_categories=[AIErrorCategory.SERVER_ERROR] if index < 4 else [],
        )
        for index in range(5)
    }

    class StreamingRouter(_ModelRoutingAdapter):
        async def stream(self, http, endpoint, credential, request, *, timeout=None):
            response = await self.chat(
                http, endpoint, credential, request, timeout=timeout
            )
            yield UnifiedStreamEvent(type="text_delta", text=response.content)
            yield UnifiedStreamEvent(type="done", usage=response.usage)

    router = StreamingRouter(adapters)
    _install_router(monkeypatch, router)
    client = UnifiedAIClient(
        fallback_config=FallbackConfig(max_retries=0, initial_retry_delay=0),
    )
    candidates = [
        _candidate(ProtocolFamily.OPENAI_COMPATIBLE, model) for model in adapters
    ]
    try:
        if stream:
            events = [
                event
                async for event in client.stream_with_retry(
                    candidates, [UnifiedMessage(role="user", content="hi")], role="main"
                )
            ]
            assert events[0].text == "ok"
        else:
            response = await client.call_with_retry(
                candidates,
                [UnifiedMessage(role="user", content="hi")],
                model="primary",
                role="main",
            )
            assert response.content == "ok"
        assert router.call_models == list(adapters)
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_explicit_reorder_invalidates_sticky_success(monkeypatch):
    primary = _StubAdapter(fail_categories=[AIErrorCategory.SERVER_ERROR])
    secondary = _StubAdapter()
    third = _StubAdapter()
    router = _ModelRoutingAdapter(
        {"primary": primary, "secondary": secondary, "third": third}
    )
    _install_router(monkeypatch, router)
    client = UnifiedAIClient(
        fallback_config=FallbackConfig(
            max_candidates=3, max_retries=0, sticky_candidate=True
        )
    )
    candidates = [
        _candidate(ProtocolFamily.OPENAI_COMPATIBLE, model)
        for model in ("primary", "secondary", "third")
    ]
    try:
        await client.call_with_retry(
            candidates,
            [UnifiedMessage(role="user", content="hi")],
            model="primary",
            role="main",
        )
        assert router.call_models == ["primary", "secondary"]
        router.call_models.clear()
        await client.call_with_retry(
            [candidates[0], candidates[2], candidates[1]],
            [UnifiedMessage(role="user", content="hi")],
            model="primary",
            role="main",
        )
        assert router.call_models == ["primary"]
    finally:
        await client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    ("enabled", "limit", "reason"),
    [(False, 0, "fallback_disabled"), (True, 1, "candidate_limit")],
)
async def test_skipped_candidates_log_identity_reason_and_activity_context(
    monkeypatch, stream, enabled, limit, reason
):
    from loguru import logger

    from backend.core.log_context import log_context
    from backend.core.logging_bridge import _patch_record

    records = []
    sink_id = logger.add(lambda message: records.append(message.record))
    monkeypatch.setattr(unified_client_module, "logger", logger.patch(_patch_record))
    primary = _candidate(
        ProtocolFamily.OPENAI_COMPATIBLE, "primary", account_id="primary-account"
    )
    skipped = _candidate(
        ProtocolFamily.OPENAI_COMPATIBLE,
        "skipped",
        account_id="skipped-account",
        credential="private-fixture-key",
    )
    _install_router(monkeypatch, _ModelRoutingAdapter({"primary": _StubAdapter()}))
    client = UnifiedAIClient(
        fallback_config=FallbackConfig(
            enabled=enabled, max_candidates=limit, max_retries=0
        ),
        logical_call_factory=lambda: "skip-logical-call",
    )
    try:
        with log_context(session_id=738, invocation_id=84):
            if stream:
                async for _ in client.stream_with_retry(
                    [primary, skipped], [], role="main"
                ):
                    pass
            else:
                await client.call_with_retry(
                    [primary, skipped], [], model="", role="main"
                )
        skips = [
            record
            for record in records
            if record["extra"].get("event") == "ai_candidate_skipped"
        ]
        assert len(skips) == 1
        extra = skips[0]["extra"]
        assert {
            key: extra[key]
            for key in (
                "session_id",
                "invocation_id",
                "logical_call_id",
                "role",
                "account_id",
                "provider",
                "model",
                "skip_reason",
            )
        } == {
            "session_id": 738,
            "invocation_id": 84,
            "logical_call_id": "skip-logical-call",
            "role": "main",
            "account_id": "skipped-account",
            "provider": skipped.provider.id,
            "model": "skipped",
            "skip_reason": reason,
        }
        assert "private-fixture-key" not in str(skips)
    finally:
        logger.remove(sink_id)
        await client.aclose()


@pytest.mark.parametrize("role", ["main", "summary"])
def test_unavailable_account_skips_keep_activity_context_and_no_credentials(
    monkeypatch, role
):
    from loguru import logger

    from backend.core.ai_protocol import role_config
    from backend.core.ai_protocol.account_store import (
        ProviderAccount,
        RoleAssignment,
        RoleBindingConfig,
    )
    from backend.core.log_context import log_context
    from backend.core.logging_bridge import _patch_record

    records = []
    sink_id = logger.add(lambda message: records.append(message.record))
    monkeypatch.setattr(role_config, "logger", logger.patch(_patch_record))
    account = ProviderAccount(
        id="disabled-account",
        name="disabled",
        provider_id="custom",
        api_key="private-disabled-key",
        enabled=False,
    )
    bindings = {
        "main": RoleBindingConfig(
            primary=RoleAssignment(account.id, "disabled-model"),
            fallback=[RoleAssignment("deleted-account", "deleted-model")],
        )
    }
    if role == "summary":
        bindings[role] = RoleBindingConfig(primary=RoleAssignment("main", "follow"))
    try:
        with log_context(session_id=738, invocation_id=84):
            assert (
                role_config.resolve_role_from_snapshot(
                    role, {account.id: account}, bindings
                )
                is None
            )
        skips = [
            record["extra"]
            for record in records
            if record["extra"].get("event") == "ai_candidate_skipped"
        ]
        assert [
            (
                record["account_id"],
                record["provider"],
                record["model"],
                record["skip_reason"],
            )
            for record in skips
        ] == [
            ("disabled-account", "custom", "disabled-model", "account_disabled"),
            ("deleted-account", None, "deleted-model", "account_unavailable"),
        ]
        assert all(
            record["session_id"] == 738 and record["invocation_id"] == 84
            for record in skips
        )
        assert "private-disabled-key" not in str(skips)
    finally:
        logger.remove(sink_id)
