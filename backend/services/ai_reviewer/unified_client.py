"""统一 AI 客户端 / Unified AI client.

按角色（main / summary / agent_team）解析候选链，执行：
- 重试循环（沿用现有退避策略）
- 上下文超限恢复（压缩后同模型重试）
- 跨协议回退（重试耗尽后切下一候选）
- 归一化响应与链路追踪

Resolves a candidate chain per role (main / summary / agent_team) and
orchestrates retry, context-overflow recovery, cross-protocol fallback,
normalized responses, and attempt tracing.
"""

from __future__ import annotations

import asyncio
import random
import time
from contextlib import suppress
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Self
from uuid import uuid4

import httpx
from loguru import logger

from backend.core.ai_protocol import registry as _protocol_registry
from backend.core.ai_protocol.adapters.base import ProtocolAdapter
from backend.core.ai_protocol.errors import (
    AIError,
    AllCandidatesFailedError,
    ContextOverflowError,
    ReviewCancelledError,
)
from backend.core.ai_protocol.gemini_continuation import bind_gemini_route
from backend.core.ai_protocol.models import (
    AIErrorCategory,
    OptionalTransientModelContext,
    ResolvedModel,
    TransientModelContext,
    UnifiedMessage,
    UnifiedRequest,
    UnifiedResponse,
    UnifiedTool,
    images_from_mapping,
    strip_message_images,
)
from backend.core.ai_protocol.request_policy import (
    filter_reasoning_params,
    resolve_effective_request_policy,
)
from backend.core.ai_protocol.stream_response import (
    as_buffered_stream_request,
    can_stream_response,
    collect_stream_response,
    complete_provider_response,
    response_events,
)
from backend.core.log_context import (
    model_log_fields,
    traced_operation,
    update_log_context,
)
from backend.core.log_sanitizer import sanitize_exception_text, sensitive_log_scope
from backend.services.activity_observability.contracts import (
    EffectiveReasoningSnapshot,
)
from backend.services.ai_reviewer.compression.errors import UsagePersistenceError
from backend.services.ai_usage_service import (
    ProviderUsageMeter,
    is_billing_failure,
    metered_stream,
)


def _get_adapter(family):
    """通过 registry 模块属性访问，便于测试 monkeypatch / Module-attribute access for testability."""
    return _protocol_registry.get_adapter(family)


# 压缩器延迟导入，避免循环依赖 / lazy import to avoid circular dependency
if TYPE_CHECKING:
    from backend.services.ai_reviewer.compression.unified_compressor import (
        UnifiedContextCompressor,
    )


@dataclass
class FallbackConfig:
    """故障转移配置 / Fallback configuration."""

    enabled: bool = True
    # Zero follows the entire configured chain; a positive value includes primary.
    max_candidates: int = 0
    # Number of retries after the initial request (0 still sends one request).
    max_retries: int = 3
    inactivity_timeout: float = 120.0
    initial_retry_delay: float = 1.0
    # 是否记忆并优先使用上次成功的候选（按 role）/ prefer last-winning candidate per role
    sticky_candidate: bool = False


@dataclass
class AttemptRecord:
    """单次尝试记录 / A single attempt record."""

    provider: str
    model: str
    category: str
    elapsed: float
    retry: int
    fallback_reason: str = ""


@dataclass(slots=True)
class _CallState:
    """Mutable state that belongs to one logical model call.

    ``UnifiedAIClient`` is shared by the global review worker. Keeping the
    observer or retry linkage on the client instance lets concurrent PR lanes
    overwrite each other, so all request-specific state lives here instead.
    """

    observer: Any
    logical_call_factory: Any
    fallback_config: FallbackConfig
    last_attempt_id: int | None = None
    transient_context: TransientModelContext | None = None


def _filter_params_by_capability(
    metadata: Any,
    *,
    temperature: float | None,
    top_p: float | None,
    top_k: int | None,
    thinking: dict[str, Any] | None,
    effort: str | None,
) -> dict[str, Any]:
    """Compatibility alias for the shared effective-parameter resolver."""
    return filter_reasoning_params(
        metadata,
        temperature=temperature,
        top_p=top_p,
        top_k=top_k,
        thinking=thinking,
        effort=effort,
    )


def _reasoning_mode(value: Any, *, supported: bool) -> str:
    if not supported:
        return "unsupported"
    if value is None or value is False:
        return "disabled"
    if isinstance(value, dict):
        raw = str(value.get("type") or "").strip().lower()
        if raw in {"adaptive", "enabled"}:
            return "adaptive" if raw == "adaptive" else "forced"
        if raw in {"disabled", "off", "none"}:
            return "disabled"
        return "forced"
    raw = str(value).strip().lower()
    if raw in {"adaptive", "forced", "disabled", "unsupported"}:
        return raw
    return "forced"


def _effective_reasoning_snapshot(
    candidate: ResolvedModel,
    request: UnifiedRequest,
    *,
    requested_thinking: Any,
    requested_effort: str | None,
) -> EffectiveReasoningSnapshot:
    """Capture the final, credential-free settings of one concrete send."""
    caps = candidate.model.capabilities
    configured = candidate.model.reasoning_params
    requested_thinking_value = (
        requested_thinking if requested_thinking is not None else configured.thinking
    )
    requested_effort_value = (
        requested_effort if requested_effort is not None else configured.effort
    )
    protocol = getattr(
        candidate.effective_protocol,
        "value",
        candidate.effective_protocol,
    )
    return EffectiveReasoningSnapshot(
        requested_thinking_mode=_reasoning_mode(
            requested_thinking_value,
            supported=True,
        ),
        effective_thinking_mode=_reasoning_mode(
            request.thinking,
            supported=caps.thinking,
        ),
        requested_effort=str(requested_effort_value or "default"),
        effective_effort=(
            "unsupported" if not caps.effort else str(request.effort or "default")
        ),
        protocol_family=str(protocol),
        max_output_tokens=request.max_tokens,
        temperature=request.temperature,
        top_p=request.top_p,
        top_k=request.top_k,
        tool_choice=request.tool_choice,
    )


def messages_from_legacy(
    messages: list[dict[str, Any]],
) -> list[UnifiedMessage]:
    """旧版 dict 消息 → UnifiedMessage（公共转换，供 agent_team 等复用）/ Legacy dict → Unified."""
    result: list[UnifiedMessage] = []
    for msg in messages:
        role = msg.get("role", "user")
        content = msg.get("content")
        if content is None and role != "assistant":
            content = ""
        tool_calls_raw = msg.get("tool_calls")
        tool_calls = None
        if tool_calls_raw:
            from backend.core.ai_protocol.models import UnifiedToolCall

            converted = []
            for tc in tool_calls_raw:
                function = (
                    tc.get("function")
                    if isinstance(tc, dict)
                    else getattr(tc, "function", None)
                )
                if function is None:
                    continue
                fname = (
                    function.get("name")
                    if isinstance(function, dict)
                    else getattr(function, "name", "")
                )
                fargs = (
                    function.get("arguments")
                    if isinstance(function, dict)
                    else getattr(function, "arguments", "")
                )
                tc_id = tc.get("id") if isinstance(tc, dict) else getattr(tc, "id", "")
                converted.append(
                    UnifiedToolCall(
                        id=tc_id or "", name=fname or "", arguments=fargs or ""
                    )
                )
            if converted:
                tool_calls = converted
        result.append(
            UnifiedMessage(
                role=role,
                content=content if isinstance(content, str) else None,
                tool_calls=tool_calls,
                tool_call_id=msg.get("tool_call_id"),
                reasoning_content=msg.get("reasoning_content"),
                name=msg.get("name"),
                images=images_from_mapping(msg.get("images")),
            )
        )
    return result


def messages_to_legacy(
    messages: list[UnifiedMessage],
) -> list[dict[str, Any]]:
    """UnifiedMessage → legacy dict without losing protocol fields.

    This is the in-process inverse of :func:`messages_from_legacy`, not a wire
    format.  Tool calls, tool identifiers, reasoning metadata, and images are
    retained so applying compressed history cannot orphan a later tool result.
    """
    result: list[dict[str, Any]] = []
    for message in messages:
        converted: dict[str, Any] = {
            "role": message.role,
            "content": message.content,
        }
        if message.tool_calls:
            converted["tool_calls"] = [
                {
                    "id": tool_call.id,
                    "type": "function",
                    "function": {
                        "name": tool_call.name,
                        "arguments": tool_call.arguments,
                    },
                }
                for tool_call in message.tool_calls
            ]
        if message.tool_call_id is not None:
            converted["tool_call_id"] = message.tool_call_id
        if message.reasoning_content is not None:
            converted["reasoning_content"] = message.reasoning_content
        if message.name is not None:
            converted["name"] = message.name
        if message.images:
            converted["images"] = [image.to_dict() for image in message.images]
        result.append(converted)
    return result


def _tools_from_legacy(
    tools: list[dict[str, Any]] | None,
) -> list[UnifiedTool] | None:
    """旧版工具 dict → UnifiedTool / Legacy tool dict → UnifiedTool."""
    if not tools:
        return None
    result: list[UnifiedTool] = []
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        if tool.get("type") == "function":
            function = tool.get("function") or {}
            result.append(
                UnifiedTool(
                    name=function.get("name", ""),
                    description=function.get("description", ""),
                    parameters=function.get("parameters")
                    or {"type": "object", "properties": {}},
                    strict=bool(function.get("strict", False)),
                    runtime_only=tool.get("runtime_only") is True,
                )
            )
        else:
            result.append(
                UnifiedTool(
                    name=tool.get("name", ""),
                    description=tool.get("description", ""),
                    parameters=tool.get("parameters")
                    or {"type": "object", "properties": {}},
                )
            )
    return result


class UnifiedAIClient:
    """统一 AI 客户端 / Unified AI client.

    用法：
        client = UnifiedAIClient()
        chain = client.resolve_chain(role="main")
        response = await client.call_with_retry(chain, messages, model=..., tools=...)
    """

    def __init__(
        self,
        *,
        http_client: httpx.AsyncClient | None = None,
        fallback_config: FallbackConfig | None = None,
        compressor: UnifiedContextCompressor | None = None,
        observer: Any = None,
        context: Any = None,
        logical_call_factory: Any = uuid4,
        usage_recorder: Any = None,
    ):
        self._http_client = http_client
        self._owns_http_client = http_client is None
        self.fallback_config = fallback_config or FallbackConfig()
        self._compressor = compressor
        self._observer = observer
        self._context = context
        self._logical_call_factory = logical_call_factory
        self._usage_recorder = usage_recorder
        self._logical_attempt_counts: dict[str, int] = {}
        # role -> credential-free candidate identity，记忆上次成功候选。
        # The identity includes account_id when available and an endpoint
        # fingerprint for legacy candidates; API keys never enter this state.
        # remember last-winning candidate per role so subsequent calls in the
        # same review skip the failed-first fallback chain.
        self._last_successful: dict[str, str] = {}
        self._candidate_orders: dict[str, tuple[str, ...]] = {}

    def _select_candidates(
        self, candidates: list[ResolvedModel], role: str, config: FallbackConfig
    ) -> list[ResolvedModel]:
        """Apply explicit limits and opt-in stickiness to the current chain.

        Reordering, replacing or disabling an account invalidates historical
        preference, including when the primary itself has not changed.
        """
        order = tuple(candidate.sticky_identity for candidate in candidates)
        if role in self._candidate_orders and self._candidate_orders[role] != order:
            self._last_successful.pop(role, None)
        self._candidate_orders[role] = order
        limit = len(candidates)
        if not config.enabled:
            limit = 1
        elif config.max_candidates > 0:
            limit = min(config.max_candidates, limit)
        selected = candidates[:limit]
        for position, candidate in enumerate(candidates[limit:], start=limit + 1):
            reason = "fallback_disabled" if not config.enabled else "candidate_limit"
            logger.bind(
                event="ai_candidate_skipped",
                role=role,
                account_id=candidate.account_id,
                provider=candidate.provider.id,
                model=candidate.model.model_id,
                skip_reason=reason,
                candidate_position=position,
                configured_candidates=len(candidates),
                limit=limit,
            ).info(
                "AI candidate skipped: role={} account={} provider={} model={} reason={}",
                role,
                candidate.account_id,
                candidate.provider.id,
                candidate.model.model_id,
                reason,
            )
        if config.sticky_candidate:
            sticky_key = self._last_successful.get(role)
            for index, candidate in enumerate(selected):
                if index and candidate.sticky_identity == sticky_key:
                    logger.bind(role=role, account_id=candidate.account_id).info(
                        "AI sticky preference selected provider={} model={} ahead of configured order",
                        candidate.provider.id,
                        candidate.model.model_id,
                    )
                    selected = [
                        selected[index],
                        *selected[:index],
                        *selected[index + 1 :],
                    ]
                    break
        return selected

    def _remember_successful_candidate(
        self,
        role: str,
        candidate: ResolvedModel,
        candidates: list[ResolvedModel],
        config: FallbackConfig,
    ) -> None:
        """A late response cannot restore preference from an obsolete chain."""
        if (
            config.sticky_candidate
            and self.fallback_config == config
            and self._candidate_orders.get(role)
            == tuple(item.sticky_identity for item in candidates)
        ):
            self._last_successful[role] = candidate.sticky_identity

    def _mark_logical_attempt(self, logical_call_id: str) -> None:
        self._logical_attempt_counts[logical_call_id] = (
            self._logical_attempt_counts.get(logical_call_id, 0) + 1
        )

    def _log_logical_call_summary(
        self,
        *,
        logical_call_id: str,
        role: str,
        started: float,
        winner: ResolvedModel | None,
        usage: Any = None,
        success: bool,
        outcome: str | None = None,
    ) -> None:
        attempt_count = self._logical_attempt_counts.pop(logical_call_id, 0)
        provider = winner.provider.id if winner is not None else None
        model = winner.model.model_id if winner is not None else None
        final_outcome = outcome or ("completed" if success else "failed")
        fields = {
            "logical_call_id": logical_call_id,
            "role": role,
            "winner_provider": provider,
            "winner_model": model,
            "attempt_count": attempt_count,
            "elapsed_seconds": time.monotonic() - started,
            "input_tokens": getattr(usage, "input_tokens", None),
            "output_tokens": getattr(usage, "output_tokens", None),
            "reasoning_tokens": getattr(usage, "reasoning_tokens", None),
            "cached_input_tokens": getattr(usage, "cache_read_tokens", None),
            "success": success,
            "outcome": final_outcome,
        }
        bind = getattr(logger, "bind", None)
        bound = bind(**fields) if callable(bind) else logger
        if final_outcome == "cancelled":
            bound.info(
                "AI 逻辑调用取消: call={} role={} attempts={} elapsed={:.3f}s",
                logical_call_id,
                role,
                attempt_count,
                fields["elapsed_seconds"],
            )
        elif success:
            bound.info(
                "AI 逻辑调用完成: call={} role={} winner={}/{} attempts={} "
                "elapsed={:.3f}s",
                logical_call_id,
                role,
                provider,
                model,
                attempt_count,
                fields["elapsed_seconds"],
            )
        else:
            bound.warning(
                "AI 逻辑调用失败: call={} role={} attempts={} elapsed={:.3f}s",
                logical_call_id,
                role,
                attempt_count,
                fields["elapsed_seconds"],
            )

    async def _record_successful_usage(
        self,
        *,
        logical_call_id: str,
        call_kind: str,
        role: str,
        candidate: ResolvedModel,
        usage: Any,
    ) -> None:
        recorder = self._usage_recorder
        if recorder is None:
            # The transport boundary meters every real request, including
            # unsuccessful attempts. This hook remains for injected observers.
            return
        try:
            await recorder(
                logical_call_id=logical_call_id,
                call_kind=call_kind,
                role=role,
                candidate=candidate,
                usage=usage,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.bind(error_type=type(exc).__name__).warning(
                "AI usage 记录器失败，业务调用继续: error_type={}",
                type(exc).__name__,
            )

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._owns_http_client and self._http_client is not None:
            await self._http_client.aclose()
            self._http_client = None

    @property
    def http_client(self) -> httpx.AsyncClient:
        if self._http_client is None:
            self._http_client = httpx.AsyncClient(
                timeout=ProtocolAdapter.transport_timeout(
                    self.fallback_config.inactivity_timeout
                ),
                follow_redirects=False,
            )
        return self._http_client

    def set_compressor(self, compressor: UnifiedContextCompressor) -> None:
        self._compressor = compressor

    # ------------------------------------------------------------------
    # 核心：带故障转移的调用 / Core: fallback-aware call
    # ------------------------------------------------------------------
    @traced_operation(model_log_fields)
    async def call_with_retry(
        self,
        chain_or_candidates: Any,
        messages: list[dict[str, Any]] | list[UnifiedMessage],
        *,
        model: str,
        tools: list[dict[str, Any]] | None | list[UnifiedTool] = None,
        tool_choice: str | None = None,
        temperature: float | None = None,
        top_p: float | None = None,
        top_k: int | None = None,
        max_tokens: int | None = None,
        output_token_cap: int | None = None,
        thinking: dict[str, Any] | None = None,
        effort: str | None = None,
        timeout: float | None = None,
        role: str = "main",
        cancel_event: asyncio.Event | None = None,
        context: Any = None,
        observer: Any = None,
        logical_call_factory: Any = uuid4,
        attempt_kind: str | None = None,
        transient_context: TransientModelContext | None = None,
    ) -> UnifiedResponse:
        """统一调用入口（对外契约与旧 AIApiClient.call_with_retry 对齐）.

        chain_or_candidates: ResolvedChain 或 list[ResolvedModel]。
        messages: 统一消息或旧版 dict（门面兼容）。
        返回 UnifiedResponse（向后兼容 response.choices[0].message.xxx 访问）。
        """
        candidates = self._extract_candidates(chain_or_candidates)
        active_observer = observer if observer is not None else self._observer
        active_context = context if context is not None else self._context
        active_logical_call_factory = (
            logical_call_factory
            if logical_call_factory is not uuid4
            else self._logical_call_factory
        )
        if active_observer is not None:
            bind = getattr(active_observer, "for_context", None)
            if bind is not None:
                active_observer = bind(active_context)
            else:
                active_observer.context = active_context
        call_state = _CallState(
            observer=active_observer,
            logical_call_factory=active_logical_call_factory,
            fallback_config=replace(self.fallback_config),
            transient_context=transient_context,
        )
        if not candidates:
            raise AllCandidatesFailedError(
                f"角色 {role} 无可用 AI 候选模型，请检查配置。"
            )

        unified_messages = (
            messages
            if (messages and isinstance(messages[0], UnifiedMessage))
            else messages_from_legacy(messages)  # type: ignore[arg-type]
        )
        unified_tools = (
            tools
            if (tools and tools and isinstance(tools[0], UnifiedTool))
            else _tools_from_legacy(tools)  # type: ignore[arg-type]
        )

        requested_candidate = candidates[0]
        logical_call_id = str(call_state.logical_call_factory())
        update_log_context(logical_call_id=logical_call_id)
        selected = self._select_candidates(candidates, role, call_state.fallback_config)

        attempt_chain: list[AttemptRecord] = []
        logical_call_started = time.monotonic()
        last_error: AIError | None = None

        for idx, candidate in enumerate(selected):
            # 取消信号：立即中止整条故障转移链 / abort fast on external cancel
            if cancel_event is not None and cancel_event.is_set():
                self._log_logical_call_summary(
                    logical_call_id=logical_call_id,
                    role=role,
                    started=logical_call_started,
                    winner=None,
                    success=False,
                    outcome="cancelled",
                )
                raise ReviewCancelledError()
            served_by = f"{candidate.provider.id}/{candidate.model.model_id}"
            logger.info(
                "AI 调用候选 [{}/{}]: role={} provider={} model={}",
                idx + 1,
                len(selected),
                role,
                candidate.provider.id,
                candidate.model.model_id,
            )
            # vision 门控：能力不含 vision 的候选剔除图片附件，正文中的
            # markdown 图片链接保持原样，模型仍可读取 URL / strip images
            # for non-vision candidates; markdown links remain in the text.
            request_messages = (
                unified_messages
                if candidate.model.capabilities.vision
                else strip_message_images(unified_messages)
            )
            # Compression budgets are candidate-specific.  In particular, a
            # fallback model may need compression even when the primary model
            # can carry the original history.
            candidate_messages = unified_messages
            winner_did_compress = False
            if self._compressor is not None:
                try:
                    preflight_policy = resolve_effective_request_policy(
                        candidate,
                        request_messages,
                        role=role,
                        temperature=temperature,
                        top_p=top_p,
                        top_k=top_k,
                        thinking=thinking,
                        effort=effort,
                        max_tokens=max_tokens,
                        output_token_cap=output_token_cap,
                        tools=unified_tools,
                        clamp_to_context=False,
                        stream=False,
                    )
                    compressor_kwargs = {
                        "tracker": None,
                        "effective_max_output_tokens": max(
                            1, preflight_policy.max_output_tokens
                        ),
                        "safety_reserve_tokens": (
                            preflight_policy.safety_reserve_tokens
                        ),
                    }
                    if unified_tools:
                        compressor_kwargs["tools"] = unified_tools
                    (
                        did_compress,
                        candidate_messages,
                    ) = await self._compressor.maybe_compress(
                        candidate,
                        unified_messages,
                        **compressor_kwargs,
                    )
                    winner_did_compress = did_compress
                    request_messages = (
                        candidate_messages
                        if candidate.model.capabilities.vision
                        else strip_message_images(candidate_messages)
                    )
                    # Persist the replacement context so the observability
                    # timeline and conversation stream reflect compression.
                    if did_compress and active_observer is not None:
                        record_replacement = getattr(
                            active_observer, "record_context_replacement", None
                        )
                        if record_replacement is not None:
                            try:
                                await record_replacement(
                                    candidate_messages,
                                    trigger_reason="threshold",
                                )
                            except Exception as exc:
                                logger.warning(
                                    "主动压缩可观测性记录失败（不影响审查）: {}",
                                    sanitize_exception_text(exc),
                                )
                except UsagePersistenceError:
                    raise
                except Exception as exc:
                    if is_billing_failure(exc):
                        raise
                    logger.warning(
                        "主动压缩预检失败，按原消息继续: {}",
                        sanitize_exception_text(exc),
                    )
            policy = resolve_effective_request_policy(
                candidate,
                request_messages,
                role=role,
                temperature=temperature,
                top_p=top_p,
                top_k=top_k,
                thinking=thinking,
                effort=effort,
                max_tokens=max_tokens,
                output_token_cap=output_token_cap,
                tools=unified_tools,
                stream=False,
            )
            if not policy.fits_context:
                last_error = ContextOverflowError(
                    "模型上下文不足以容纳输入、输出上限和安全预留",
                    estimated_tokens=policy.estimated_input_tokens,
                    model=candidate.model.model_id,
                    provider=candidate.provider.id,
                )
                logger.warning(
                    "候选模型上下文预算不足，尝试下一候选: role={} provider={} "
                    "model={} estimated_input={} window={} output={} reserve={}",
                    role,
                    candidate.provider.id,
                    candidate.model.model_id,
                    policy.estimated_input_tokens,
                    policy.context_window_tokens,
                    policy.max_output_tokens,
                    policy.safety_reserve_tokens,
                )
                continue
            logger.info("AI effective request: {}", policy.safe_log_dict())

            request = UnifiedRequest(
                model=candidate.model.model_id,
                messages=list(request_messages),
                max_tokens=policy.max_output_tokens,
                tools=unified_tools,
                tool_choice=tool_choice,
                temperature=policy.temperature,
                top_p=policy.top_p,
                top_k=policy.top_k,
                thinking=policy.thinking,
                effort=policy.effort,
                stream=False,
            )
            reasoning_snapshot = _effective_reasoning_snapshot(
                candidate,
                request,
                requested_thinking=thinking,
                requested_effort=effort,
            )

            start = time.monotonic()
            try:
                response = await self._retry_candidate(
                    candidate,
                    request,
                    timeout=timeout,
                    role=role,
                    idx=idx,
                    cancel_event=cancel_event,
                    logical_call_id=logical_call_id,
                    fallback_from=call_state.last_attempt_id if idx > 0 else None,
                    initial_attempt_kind=attempt_kind if idx == 0 else None,
                    requested_candidate=requested_candidate,
                    reasoning_snapshot=reasoning_snapshot,
                    call_state=call_state,
                )
                response.meta.served_by = served_by
                response.meta.attempt_chain = [a.__dict__ for a in attempt_chain] + [
                    {
                        "provider": candidate.provider.id,
                        "model": candidate.model.model_id,
                        "category": "success",
                        "elapsed": time.monotonic() - start,
                        "retry": 0,
                    }
                ]
                response.meta.compressed = winner_did_compress
                if winner_did_compress:
                    response.meta.effective_messages = candidate_messages
                response.meta.context_window_tokens = (
                    candidate.model.context_window_tokens
                )
                response.meta.served_capabilities = candidate.model.capabilities
                if transient_context is None or not response.meta.effective_request:
                    response.meta.effective_request = policy.safe_log_dict()
                # 记录该 role 的成功候选，供后续调用 sticky 提升
                self._remember_successful_candidate(
                    role, candidate, candidates, call_state.fallback_config
                )
                logger.info(
                    "AI 调用成功 [{}/{}]: role={} served_by={}",
                    idx + 1,
                    len(selected),
                    role,
                    served_by,
                )
                await self._record_successful_usage(
                    logical_call_id=logical_call_id,
                    call_kind="chat_stream" if response.meta.streamed else "chat",
                    role=role,
                    candidate=candidate,
                    usage=response.usage,
                )
                self._log_logical_call_summary(
                    logical_call_id=logical_call_id,
                    role=role,
                    started=logical_call_started,
                    winner=candidate,
                    usage=response.usage,
                    success=True,
                )
                return response
            except asyncio.CancelledError, ReviewCancelledError:
                self._log_logical_call_summary(
                    logical_call_id=logical_call_id,
                    role=role,
                    started=logical_call_started,
                    winner=None,
                    success=False,
                    outcome="cancelled",
                )
                raise
            except AIError as exc:
                last_error = exc
                attempt_chain.append(
                    AttemptRecord(
                        provider=candidate.provider.id,
                        model=candidate.model.model_id,
                        category=exc.category.value,
                        elapsed=time.monotonic() - start,
                        retry=0,
                        fallback_reason=sanitize_exception_text(
                            exc, secrets=(candidate.credential,)
                        )[:200],
                    )
                )
                logger.warning(
                    "AI 候选失败 [{}/{}]: {} | category={} err={}",
                    idx + 1,
                    len(selected),
                    served_by,
                    exc.category.value,
                    sanitize_exception_text(exc, secrets=(candidate.credential,)),
                )

                if getattr(exc, "output_started", False):
                    self._log_logical_call_summary(
                        logical_call_id=logical_call_id,
                        role=role,
                        started=logical_call_started,
                        winner=None,
                        success=False,
                        usage=exc.usage,
                    )
                    raise

                # 认证、权限和模型不存在：当前候选不重试，直接故障转移。
                if exc.is_fallback_only:
                    continue

                # 所有其余归一化错误都继续进入重试/故障转移路径；上下文超限
                # 额外尝试压缩恢复 / all other normalized errors retry/fail over;
                # context overflow also gets a compression recovery attempt.
                # 上下文超限：尝试压缩恢复 / context overflow: compress & retry
                if exc.category == AIErrorCategory.CONTEXT_OVERFLOW:
                    try:
                        recovered = await self._attempt_compress_recovery(
                            candidate=candidate,
                            messages=candidate_messages,
                            request=request,
                            remaining=selected[idx + 1 :],
                            attempt_chain=attempt_chain,
                            timeout=timeout,
                            role=role,
                            cancel_event=cancel_event,
                            logical_call_id=logical_call_id,
                            retry_of_attempt_id=call_state.last_attempt_id,
                            call_state=call_state,
                            reasoning_snapshot=reasoning_snapshot,
                        )
                    except asyncio.CancelledError, ReviewCancelledError:
                        self._log_logical_call_summary(
                            logical_call_id=logical_call_id,
                            role=role,
                            started=logical_call_started,
                            winner=None,
                            success=False,
                            outcome="cancelled",
                        )
                        raise
                    if recovered is not None:
                        recovered.meta.compressed = True
                        recovered.meta.served_by = served_by
                        recovered.meta.context_window_tokens = (
                            candidate.model.context_window_tokens
                        )
                        recovered.meta.served_capabilities = (
                            candidate.model.capabilities
                        )
                        # 压缩重试成功仍属于该候选，记录 sticky
                        self._remember_successful_candidate(
                            role, candidate, candidates, call_state.fallback_config
                        )
                        await self._record_successful_usage(
                            logical_call_id=logical_call_id,
                            call_kind="chat_stream"
                            if recovered.meta.streamed
                            else "chat",
                            role=role,
                            candidate=candidate,
                            usage=recovered.usage,
                        )
                        self._log_logical_call_summary(
                            logical_call_id=logical_call_id,
                            role=role,
                            started=logical_call_started,
                            winner=candidate,
                            usage=recovered.usage,
                            success=True,
                        )
                        return recovered
                    # 压缩无法恢复，继续回退到下一候选 / continue to next candidate
                    continue

                # 其他可恢复错误：重试耗尽 → 回退下一候选 / exhausted → next candidate
                continue

        # 全部候选失败 / all candidates failed
        if last_error and last_error.category == AIErrorCategory.CONTEXT_OVERFLOW:
            self._log_logical_call_summary(
                logical_call_id=logical_call_id,
                role=role,
                started=logical_call_started,
                winner=None,
                success=False,
            )
            raise ContextOverflowError(
                f"所有候选模型均无法承载当前上下文（尝试 {len(attempt_chain)} 次）",
                attempted_candidates=[a.model for a in attempt_chain],
            )
        self._log_logical_call_summary(
            logical_call_id=logical_call_id,
            role=role,
            started=logical_call_started,
            winner=None,
            success=False,
        )
        raise AllCandidatesFailedError(
            f"角色 {role} 所有候选模型均失败",
            attempts=[a.__dict__ for a in attempt_chain],
        ) from last_error

    @traced_operation(model_log_fields)
    async def stream_with_retry(
        self,
        chain_or_candidates: Any,
        messages: list[dict[str, Any]] | list[UnifiedMessage],
        *,
        model: str = "",
        temperature: float | None = None,
        tools: list[dict[str, Any]] | list[UnifiedTool] | None = None,
        top_p: float | None = None,
        top_k: int | None = None,
        max_tokens: int | None = None,
        output_token_cap: int | None = None,
        thinking: dict[str, Any] | None = None,
        effort: str | None = None,
        timeout: float | None = None,
        role: str = "main",
        cancel_event: asyncio.Event | None = None,
        context: Any = None,
        observer: Any = None,
        logical_call_factory: Any = uuid4,
        compress_input: bool = True,
    ):
        """Public streaming path with the same observed-send boundary as chat."""
        config = replace(self.fallback_config)
        candidates = self._extract_candidates(chain_or_candidates)
        if not candidates:
            raise AllCandidatesFailedError(f"角色 {role} 无可用 AI 候选模型")
        active_observer = observer if observer is not None else self._observer
        active_context = context if context is not None else self._context
        active_logical_call_factory = (
            logical_call_factory
            if logical_call_factory is not uuid4
            else self._logical_call_factory
        )
        if active_observer is not None:
            bind = getattr(active_observer, "for_context", None)
            if bind is not None:
                active_observer = bind(active_context)
            else:
                active_observer.context = active_context
        unified_messages = (
            messages
            if (messages and isinstance(messages[0], UnifiedMessage))
            else messages_from_legacy(messages)  # type: ignore[arg-type]
        )
        unified_tools = (
            tools
            if tools and isinstance(tools[0], UnifiedTool)
            else _tools_from_legacy(tools)  # type: ignore[arg-type]
        )
        requested_candidate = candidates[0]
        logical_call_id = str(active_logical_call_factory())
        update_log_context(logical_call_id=logical_call_id)
        selected = self._select_candidates(candidates, role, config)
        logical_call_started = time.monotonic()
        read_timeout = self._read_timeout(timeout, config)
        last_error: AIError | None = None
        previous_attempt_id: int | None = None
        for candidate_index, candidate in enumerate(selected):
            fallback_from_id = previous_attempt_id
            request_messages = (
                unified_messages
                if candidate.model.capabilities.vision
                else strip_message_images(unified_messages)
            )
            # Streaming fallback candidates can have a smaller context window
            # than the primary candidate; compress against each actual model.
            candidate_messages = unified_messages
            if compress_input and self._compressor is not None:
                try:
                    preflight_policy = resolve_effective_request_policy(
                        candidate,
                        request_messages,
                        role=role,
                        temperature=temperature,
                        top_p=top_p,
                        top_k=top_k,
                        thinking=thinking,
                        effort=effort,
                        max_tokens=max_tokens,
                        output_token_cap=output_token_cap,
                        tools=unified_tools,
                        clamp_to_context=False,
                        stream=True,
                    )
                    compressor_kwargs = (
                        {"tools": unified_tools} if unified_tools else {}
                    )
                    (
                        _compressed,
                        candidate_messages,
                    ) = await self._compressor.maybe_compress(
                        candidate,
                        unified_messages,
                        tracker=None,
                        effective_max_output_tokens=max(
                            1, preflight_policy.max_output_tokens
                        ),
                        safety_reserve_tokens=(preflight_policy.safety_reserve_tokens),
                        **compressor_kwargs,
                    )
                    request_messages = (
                        candidate_messages
                        if candidate.model.capabilities.vision
                        else strip_message_images(candidate_messages)
                    )
                except UsagePersistenceError:
                    raise
                except Exception as exc:
                    if is_billing_failure(exc):
                        raise
                    logger.warning(
                        "流式主动压缩预检失败，按原消息继续: {}",
                        sanitize_exception_text(exc),
                    )
            policy = resolve_effective_request_policy(
                candidate,
                request_messages,
                role=role,
                temperature=temperature,
                top_p=top_p,
                top_k=top_k,
                thinking=thinking,
                effort=effort,
                max_tokens=max_tokens,
                output_token_cap=output_token_cap,
                tools=unified_tools,
                stream=True,
            )
            if not policy.fits_context:
                last_error = ContextOverflowError(
                    "模型上下文不足以容纳输入、输出上限和安全预留",
                    estimated_tokens=policy.estimated_input_tokens,
                    model=candidate.model.model_id,
                    provider=candidate.provider.id,
                )
                logger.warning(
                    "流式候选模型上下文预算不足，尝试下一候选: role={} model={}",
                    role,
                    candidate.model.model_id,
                )
                continue
            logger.info("AI effective request: {}", policy.safe_log_dict())
            request = UnifiedRequest(
                model=candidate.model.model_id,
                messages=list(request_messages),
                max_tokens=policy.max_output_tokens,
                temperature=policy.temperature,
                top_p=policy.top_p,
                top_k=policy.top_k,
                thinking=policy.thinking,
                effort=policy.effort,
                tools=unified_tools,
                stream=True,
                accept_buffered_response=bool(unified_tools),
                include_stream_usage=getattr(
                    candidate.model.capabilities, "stream_usage", True
                ),
            )
            request = bind_gemini_route(request, candidate)
            reasoning_snapshot = _effective_reasoning_snapshot(
                candidate,
                request,
                requested_thinking=thinking,
                requested_effort=effort,
            )
            if not candidate.model.capabilities.streaming:
                call_state = _CallState(
                    observer=active_observer,
                    logical_call_factory=active_logical_call_factory,
                    fallback_config=config,
                    last_attempt_id=previous_attempt_id,
                )
                try:
                    response = await self._retry_candidate(
                        candidate,
                        request,
                        timeout=timeout,
                        role=role,
                        idx=candidate_index,
                        cancel_event=cancel_event,
                        logical_call_id=logical_call_id,
                        fallback_from=fallback_from_id if candidate_index else None,
                        requested_candidate=requested_candidate,
                        reasoning_snapshot=reasoning_snapshot,
                        call_state=call_state,
                    )
                except AIError as exc:
                    last_error = exc
                    previous_attempt_id = call_state.last_attempt_id
                    continue
                self._remember_successful_candidate(role, candidate, candidates, config)
                await self._record_successful_usage(
                    logical_call_id=logical_call_id,
                    call_kind="chat",
                    role=role,
                    candidate=candidate,
                    usage=response.usage,
                )
                self._log_logical_call_summary(
                    logical_call_id=logical_call_id,
                    role=role,
                    started=logical_call_started,
                    winner=candidate,
                    usage=response.usage,
                    success=True,
                )
                for event in response_events(response):
                    yield event
                return
            # max_retries counts failures after the initial request.
            for retry_index in range(config.max_retries + 1):
                if cancel_event is not None and cancel_event.is_set():
                    self._log_logical_call_summary(
                        logical_call_id=logical_call_id,
                        role=role,
                        started=logical_call_started,
                        winner=None,
                        success=False,
                        outcome="cancelled",
                    )
                    raise ReviewCancelledError()
                emitted = False
                final_usage = None
                sender = active_observer
                events = None
                try:
                    adapter = _get_adapter(candidate.effective_protocol)
                    if sender is None:
                        events = adapter.stream(
                            self.http_client,
                            candidate.endpoint,
                            candidate.credential,
                            request,
                            timeout=read_timeout,
                        )
                    else:
                        events = sender.send_stream(
                            adapter,
                            self.http_client,
                            candidate,
                            request,
                            timeout=read_timeout,
                            logical_call_id=logical_call_id,
                            purpose=role,
                            attempt_kind=(
                                "retry"
                                if retry_index
                                else ("fallback" if candidate_index else "primary")
                            ),
                            retry_of=(previous_attempt_id if retry_index else None),
                            fallback_from=(
                                fallback_from_id
                                if candidate_index and not retry_index
                                else None
                            ),
                            requested=requested_candidate,
                            reasoning_snapshot=reasoning_snapshot,
                        )
                    events = metered_stream(
                        events,
                        candidate=candidate,
                        role=role,
                        logical_call_id=logical_call_id,
                    )
                    self._mark_logical_attempt(logical_call_id)
                    try:
                        while True:
                            try:
                                event = await self._await_with_cancel(
                                    anext(events), cancel_event
                                )
                            except StopAsyncIteration:
                                break
                            emitted = True
                            usage = getattr(event, "usage", None)
                            if usage is not None:
                                final_usage = (
                                    usage
                                    if final_usage is None
                                    else final_usage.merge_snapshot(usage)
                                )
                            yield event
                    finally:
                        await self._close_stream_iterator(events)
                    if sender is not None:
                        previous_attempt_id = sender.last_attempt_id
                    self._remember_successful_candidate(
                        role, candidate, candidates, config
                    )
                    await self._record_successful_usage(
                        logical_call_id=logical_call_id,
                        call_kind="chat_stream",
                        role=role,
                        candidate=candidate,
                        usage=final_usage,
                    )
                    self._log_logical_call_summary(
                        logical_call_id=logical_call_id,
                        role=role,
                        started=logical_call_started,
                        winner=candidate,
                        usage=final_usage,
                        success=True,
                    )
                    return
                except asyncio.CancelledError, ReviewCancelledError:
                    self._log_logical_call_summary(
                        logical_call_id=logical_call_id,
                        role=role,
                        started=logical_call_started,
                        winner=None,
                        success=False,
                        outcome="cancelled",
                    )
                    raise
                except (AIError, TimeoutError) as failure:
                    exc = (
                        failure
                        if isinstance(failure, AIError)
                        else AIError(
                            AIErrorCategory.NETWORK,
                            "Provider response stalled",
                            cause=failure,
                        )
                    )
                    last_error = exc
                    if sender is not None:
                        previous_attempt_id = sender.last_attempt_id
                    # Once any stream event is visible to the caller, replaying a
                    # retry/fallback would duplicate output. Surface the error.
                    if emitted:
                        self._log_logical_call_summary(
                            logical_call_id=logical_call_id,
                            role=role,
                            started=logical_call_started,
                            winner=None,
                            success=False,
                        )
                        raise exc
                    if exc.is_fallback_only:
                        # 当前候选的认证/权限/模型错误不重试，直接尝试下一候选。
                        break
                    if not exc.is_retryable:
                        # BAD_REQUEST / REFUSAL 对相同 payload 是确定性的。
                        break
                    if retry_index < config.max_retries:
                        try:
                            await self._abortable_sleep(
                                self._calculate_delay(retry_index, config), cancel_event
                            )
                        except asyncio.CancelledError, ReviewCancelledError:
                            self._log_logical_call_summary(
                                logical_call_id=logical_call_id,
                                role=role,
                                started=logical_call_started,
                                winner=None,
                                success=False,
                                outcome="cancelled",
                            )
                            raise
                        continue
                    break
        if last_error is not None:
            self._log_logical_call_summary(
                logical_call_id=logical_call_id,
                role=role,
                started=logical_call_started,
                winner=None,
                success=False,
            )
            raise AllCandidatesFailedError(
                f"角色 {role} 所有流式候选模型均失败",
                attempts=[
                    {
                        "provider": item.provider.id,
                        "model": item.model.model_id,
                    }
                    for item in selected
                ],
            ) from last_error
        self._log_logical_call_summary(
            logical_call_id=logical_call_id,
            role=role,
            started=logical_call_started,
            winner=None,
            success=False,
        )
        raise AllCandidatesFailedError(f"角色 {role} 所有流式候选模型均失败")

    # ------------------------------------------------------------------
    async def _retry_candidate(
        self,
        candidate: ResolvedModel,
        request: UnifiedRequest,
        *,
        timeout: float | None,
        role: str,
        idx: int,
        cancel_event: asyncio.Event | None = None,
        logical_call_id: str = "",
        fallback_from: int | None = None,
        initial_attempt_kind: str | None = None,
        initial_retry_of: int | None = None,
        requested_candidate: ResolvedModel | None = None,
        reasoning_snapshot: EffectiveReasoningSnapshot | None = None,
        call_state: _CallState,
    ) -> UnifiedResponse:
        adapter = _get_adapter(candidate.effective_protocol)
        cfg = call_state.fallback_config
        read_timeout = self._read_timeout(timeout, cfg)
        sender = call_state.observer
        uses_stream = can_stream_response(adapter, candidate) and (
            sender is None or hasattr(sender, "send_stream")
        )
        request = (
            as_buffered_stream_request(request, candidate)
            if uses_stream
            else replace(request, stream=False)
        )
        request = bind_gemini_route(request, candidate)
        last_exc: AIError | None = None
        for attempt in range(cfg.max_retries + 1):
            if cancel_event is not None and cancel_event.is_set():
                raise ReviewCancelledError()
            try:
                transient_text = (
                    await self._await_with_cancel(
                        call_state.transient_context(), cancel_event
                    )
                    if call_state.transient_context is not None
                    else None
                )
                wire_request = request
                transient_policy = None
                if transient_text is not None:
                    if (
                        not isinstance(transient_text, str)
                        or len(transient_text.encode("utf-8")) > 32 * 1024
                    ):
                        raise ValueError(
                            "Transient model context exceeds its text contract"
                        )
                    outgoing = [
                        *request.messages,
                        UnifiedMessage(role="user", content=transient_text),
                    ]
                    transient_policy = resolve_effective_request_policy(
                        candidate,
                        outgoing,
                        role=role,
                        max_tokens=request.max_tokens,
                        temperature=request.temperature,
                        top_p=request.top_p,
                        top_k=request.top_k,
                        thinking=request.thinking,
                        effort=request.effort,
                        tools=request.tools,
                        stream=request.stream,
                    )
                    if transient_policy.fits_context:
                        wire_request = replace(
                            request,
                            messages=outgoing,
                            max_tokens=transient_policy.max_output_tokens,
                        )
                    elif isinstance(
                        call_state.transient_context, OptionalTransientModelContext
                    ):
                        transient_text = None
                        transient_policy = None
                    else:
                        raise ContextOverflowError(
                            "Transient model context does not fit the candidate",
                            estimated_tokens=transient_policy.estimated_input_tokens,
                            model=candidate.model.model_id,
                            provider=candidate.provider.id,
                        )
                if cancel_event is not None and cancel_event.is_set():
                    raise ReviewCancelledError()
                async with ProviderUsageMeter.for_candidate(
                    candidate,
                    call_kind="chat_stream" if uses_stream else "chat",
                    role=role,
                    logical_call_id=logical_call_id,
                ) as usage_meter:
                    self._mark_logical_attempt(logical_call_id)
                    with sensitive_log_scope(candidate.credential, transient_text):
                        if sender is None:
                            response = await self._await_with_cancel(
                                complete_provider_response(
                                    adapter,
                                    self.http_client,
                                    candidate,
                                    wire_request,
                                    timeout=read_timeout,
                                ),
                                cancel_event,
                            )
                        else:
                            attempt_kind = (
                                "retry"
                                if attempt
                                else (
                                    initial_attempt_kind
                                    or (
                                        "fallback"
                                        if fallback_from is not None
                                        else "primary"
                                    )
                                )
                            )
                            options = {
                                "timeout": read_timeout,
                                "logical_call_id": logical_call_id
                                or str(call_state.logical_call_factory()),
                                "attempt_kind": attempt_kind,
                                "purpose": role,
                                "retry_of": call_state.last_attempt_id
                                if attempt
                                else initial_retry_of,
                                "fallback_from": fallback_from,
                                "requested": requested_candidate or candidate,
                                "reasoning_snapshot": reasoning_snapshot,
                            }
                            if wire_request is not request:
                                options["provider_request"] = wire_request
                            if uses_stream:
                                try:
                                    events = sender.send_stream(
                                        adapter,
                                        self.http_client,
                                        candidate,
                                        request,
                                        **options,
                                    )
                                    response = await self._await_with_cancel(
                                        collect_stream_response(events), cancel_event
                                    )
                                finally:
                                    call_state.last_attempt_id = sender.last_attempt_id
                            else:
                                (
                                    response,
                                    call_state.last_attempt_id,
                                ) = await self._await_with_cancel(
                                    sender.send_chat(
                                        adapter,
                                        self.http_client,
                                        candidate,
                                        request,
                                        **options,
                                    ),
                                    cancel_event,
                                )
                    usage_meter.usage = response.usage
                if transient_policy is not None:
                    response.meta.effective_request = transient_policy.safe_log_dict()
                return response
            except AIError as exc:
                last_exc = exc
                if (
                    getattr(exc, "output_started", False)
                    or exc.category == AIErrorCategory.CONTEXT_OVERFLOW
                    or exc.is_fallback_only
                    or not exc.is_retryable
                    or attempt >= cfg.max_retries
                ):
                    raise
                delay = self._calculate_delay(attempt, cfg)
                logger.warning(
                    "AI 调用失败 [{}]: {}，{:.1f}s 后重试 ({}/{}) role={} model={}",
                    exc.category.value,
                    sanitize_exception_text(exc, secrets=(candidate.credential,))[:160],
                    delay,
                    attempt + 1,
                    cfg.max_retries + 1,
                    role,
                    candidate.model.model_id,
                )
                await self._abortable_sleep(delay, cancel_event)
        # 不可达 / unreachable
        raise last_exc  # type: ignore[misc]

    @staticmethod
    def _read_timeout(timeout: float | None, config: FallbackConfig) -> float | None:
        """Select response read inactivity, with no elapsed-time budget."""
        return (
            config.inactivity_timeout
            if timeout is None
            else (timeout if timeout > 0 else None)
        )

    @staticmethod
    async def _await_with_cancel(awaitable, cancel_event: asyncio.Event | None):
        """Race explicit cancellation in the owning task, retaining stream scope."""
        if cancel_event is None:
            return await awaitable
        owner = asyncio.current_task()
        signal = object()

        async def watch_cancellation():
            await cancel_event.wait()
            owner.cancel(signal)

        watcher = asyncio.create_task(watch_cancellation())
        try:
            return await awaitable
        except asyncio.CancelledError as exc:
            if exc.args != (signal,):
                raise
            owner.uncancel()
            if owner.cancelling():
                raise
            error = ReviewCancelledError()
            error.usage = getattr(exc, "usage", None)
            error.usage_complete = False
            raise error from exc
        finally:
            watcher.cancel()
            with suppress(asyncio.CancelledError):
                await watcher

    @staticmethod
    async def _close_stream_iterator(events: Any) -> None:
        """Close a stream iterator after timeout/cancellation without leaking it."""
        if events is None:
            return
        close = getattr(events, "aclose", None)
        if not callable(close):
            return
        try:
            await close()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("关闭 AI 流迭代器失败（忽略）: {}", type(exc).__name__)

    @staticmethod
    async def _abortable_sleep(
        delay: float, cancel_event: asyncio.Event | None
    ) -> None:
        """退避等待，cancel_event 被 set 时立即抛出 ReviewCancelledError。

        用 asyncio.wait(FIRST_COMPLETED) 让 sleep 与 event 竞速；先完成的胜出，
        另一个 task 主动 cancel 以避免悬挂。无 cancel_event 时退化为普通 sleep。
        """
        if cancel_event is None:
            await asyncio.sleep(delay)
            return
        sleep_task = asyncio.ensure_future(asyncio.sleep(delay))
        event_task = asyncio.ensure_future(cancel_event.wait())
        try:
            await asyncio.wait(
                {sleep_task, event_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            for task in (sleep_task, event_task):
                if not task.done():
                    task.cancel()
        if cancel_event.is_set():
            raise ReviewCancelledError()

    def _calculate_delay(self, attempt: int, config: FallbackConfig) -> float:
        """混合退避 + 抖动（沿用旧策略）/ Hybrid backoff with jitter (legacy)."""
        initial = config.initial_retry_delay
        if attempt < 3:
            delay = initial * (2**attempt)
        else:
            delay = initial * 8 * (2 ** (attempt - 3))
        jitter = random.uniform(0.8, 1.2)
        return delay * jitter

    # ------------------------------------------------------------------
    # 上下文超限压缩恢复 / Context-overflow compression recovery
    # ------------------------------------------------------------------
    async def _attempt_compress_recovery(
        self,
        *,
        candidate: ResolvedModel,
        messages: list[UnifiedMessage],
        request: UnifiedRequest,
        remaining: list[ResolvedModel],
        attempt_chain: list[AttemptRecord],
        timeout: float | None,
        role: str,
        logical_call_id: str,
        retry_of_attempt_id: int | None,
        call_state: _CallState,
        reasoning_snapshot: EffectiveReasoningSnapshot | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> UnifiedResponse | None:
        """压缩后同候选重试；仍超限则返回 None 交由上层回退.

        Compress then retry the same candidate; if still overflowing, return
        None so the caller falls back to the next candidate.
        """
        if self._compressor is None or not getattr(self._compressor, "enabled", True):
            return None
        compressor_kwargs = {
            "system": request.system,
            "max_output_tokens": request.max_tokens,
        }
        if request.tools:
            compressor_kwargs["tools"] = request.tools
        try:
            compressed = await self._compressor.compress_for_candidate(
                candidate=candidate,
                messages=messages,
                **compressor_kwargs,
            )
        except UsagePersistenceError:
            raise
        except Exception as exc:
            logger.warning("压缩恢复失败: {}", sanitize_exception_text(exc))
            return None
        if compressed is None:
            return None
        if call_state.observer is not None:
            record_replacement = getattr(
                call_state.observer, "record_context_replacement", None
            )
            if record_replacement is not None:
                try:
                    await record_replacement(
                        compressed,
                        trigger_reason="provider_overflow",
                    )
                except Exception as exc:
                    logger.warning(
                        "压缩上下文持久化失败，跳过压缩重试: {}",
                        sanitize_exception_text(exc),
                    )
                    return None

        compressed_request = UnifiedRequest(
            model=request.model,
            messages=(
                compressed
                if candidate.model.capabilities.vision
                else strip_message_images(compressed)
            ),
            max_tokens=request.max_tokens,
            system=request.system,
            tools=request.tools,
            tool_choice=request.tool_choice,
            temperature=request.temperature,
            top_p=request.top_p,
            top_k=request.top_k,
            thinking=request.thinking,
            effort=request.effort,
            stream=False,
        )
        start = time.monotonic()
        try:
            response = await self._retry_candidate(
                candidate,
                compressed_request,
                timeout=timeout,
                role=role,
                idx=0,
                cancel_event=cancel_event,
                logical_call_id=logical_call_id,
                initial_attempt_kind="compression_retry",
                initial_retry_of=retry_of_attempt_id,
                call_state=call_state,
                reasoning_snapshot=reasoning_snapshot,
            )
            response.meta.compressed = True
            response.meta.effective_messages = compressed
            response.meta.fallback_reason = "compressed-retry"
            attempt_chain.append(
                AttemptRecord(
                    provider=candidate.provider.id,
                    model=candidate.model.model_id,
                    category="context_overflow_recovered",
                    elapsed=time.monotonic() - start,
                    retry=0,
                    fallback_reason="compressed",
                )
            )
            return response
        except AIError as exc:
            if exc.category == AIErrorCategory.CONTEXT_OVERFLOW and not getattr(
                exc, "output_started", False
            ):
                logger.info(
                    "压缩后仍超限，回退到容量足够的候选 / still overflowing after compress"
                )
                return None
            raise

    # ------------------------------------------------------------------
    # 辅助 / Helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _extract_candidates(chain_or_candidates: Any) -> list[ResolvedModel]:
        """从 ResolvedChain 或 list 提取候选列表 / Extract candidates."""
        from backend.core.ai_protocol.resolver import ResolvedChain

        if isinstance(chain_or_candidates, ResolvedChain):
            return list(chain_or_candidates.candidates)
        if isinstance(chain_or_candidates, list):
            return [c for c in chain_or_candidates if isinstance(c, ResolvedModel)]
        return []

    # ------------------------------------------------------------------
    # 模型发现代理 / Model discovery proxy
    # ------------------------------------------------------------------
    async def discover_models(
        self,
        candidate: ResolvedModel,
    ) -> list[Any]:
        """通过适配器列出模型（供 Setup/config 调用）/ List models via adapter."""
        adapter = _get_adapter(candidate.effective_protocol)
        return await adapter.list_models(
            self.http_client, candidate.endpoint, candidate.credential
        )

    async def fetch_model_metadata(
        self,
        candidate: ResolvedModel,
        model_id: str,
    ) -> Any | None:
        """通过适配器获取单个模型元数据 / Fetch one model via adapter."""
        adapter = _get_adapter(candidate.effective_protocol)
        return await adapter.fetch_model_metadata(
            self.http_client, candidate.endpoint, candidate.credential, model_id
        )


__all__ = [
    "AttemptRecord",
    "FallbackConfig",
    "UnifiedAIClient",
]
