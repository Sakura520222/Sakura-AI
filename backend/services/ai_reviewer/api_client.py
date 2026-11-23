"""统一 AI 调用门面 / Unified AI client facade.

所有调用都必须显式指定角色；模型、端点、凭据和故障转移候选链只从
ai_account.* 与 ai_role_bindings 解析。旧 OpenAI SDK 与扁平配置不再参与运行时。
"""

from __future__ import annotations

import hashlib
from dataclasses import replace
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from loguru import logger

from backend.core.ai_protocol.errors import AllCandidatesFailedError
from backend.core.ai_protocol.models import TransientModelContext
from backend.core.time_service import now_utc
from backend.services.activity_observability.contracts import (
    InvocationContext,
    RoleConfigSnapshot,
)

if TYPE_CHECKING:
    import asyncio

    from backend.core.ai_protocol.models import ResolvedModel


class AIEmptyResponseError(Exception):
    """AI 返回空响应时抛出的异常 / Raised when AI returns an empty response."""


class PromptTooLongError(Exception):
    """保留旧异常类型，供上层兼容捕获 / Compatibility exception for callers."""

    def __init__(
        self,
        message: str,
        estimated_tokens: int = 0,
        model: str = "",
        original_error: Exception | None = None,
    ):
        super().__init__(message)
        self.estimated_tokens = estimated_tokens
        self.model = model
        self.original_error = original_error
        self.user_message = (
            f"审查内容超出模型上下文长度限制（模型: {model}，估算 ~{estimated_tokens} tokens），"
            "已尝试自动精简或压缩。"
        )


class AIApiClient:
    """角色驱动的统一 AI 调用门面 / Role-driven unified AI facade.

    调用方只能传递 role 和请求参数；UnifiedAIClient 负责从账号、角色绑定和
    单模型覆盖中解析实际模型、端点、凭据、协议和故障转移链。
    """

    def __init__(
        self,
        *,
        context: InvocationContext | None = None,
        observer: Any = None,
        logical_call_factory: Any = uuid4,
        compressor: Any | None = None,
    ):
        self._unified_client: Any | None = None
        self._context = context
        self._observer = observer
        self._logical_call_factory = logical_call_factory
        self._compressor = compressor
        self._compressor_initialized = compressor is not None
        self._owns_compressor = compressor is None

    async def aclose(self) -> None:
        """Release transports created by this facade."""
        try:
            if self._unified_client is not None:
                await self._unified_client.aclose()
        finally:
            if self._owns_compressor and self._compressor is not None:
                await self._compressor.aclose()

    async def call_with_retry(
        self,
        messages: list[dict[str, Any]],
        model: str = "",
        temperature: float | None = None,
        tools: list[dict] | None = None,
        tool_choice: str | None = None,
        timeout: float | None = None,
        max_tokens: int | None = None,
        output_token_cap: int | None = None,
        *,
        role: str | None = None,
        thinking: dict | None = None,
        effort: str | None = None,
        top_p: float | None = None,
        top_k: int | None = None,
        cancel_event: asyncio.Event | None = None,
        context: InvocationContext | None = None,
        observer: Any = None,
        logical_call_factory: Any = uuid4,
        attempt_kind: str | None = None,
        transient_context: TransientModelContext | None = None,
    ) -> Any:
        """按角色调用统一协议层 / Call the unified protocol layer by role."""
        if not role:
            raise ValueError("AI 调用必须显式指定 role")
        return await self._call_via_unified(
            messages=messages,
            model=model,
            temperature=temperature,
            tools=tools,
            tool_choice=tool_choice,
            timeout=timeout,
            max_tokens=max_tokens,
            output_token_cap=output_token_cap,
            role=role,
            thinking=thinking,
            effort=effort,
            top_p=top_p,
            top_k=top_k,
            cancel_event=cancel_event,
            context=context,
            observer=observer,
            logical_call_factory=logical_call_factory,
            attempt_kind=attempt_kind,
            **(
                {"transient_context": transient_context}
                if transient_context is not None
                else {}
            ),
        )

    async def stream_with_retry(
        self,
        messages: list[dict[str, Any]],
        model: str = "",
        *,
        role: str | None = None,
        temperature: float | None = None,
        tools: list[dict] | None = None,
        max_tokens: int | None = None,
        output_token_cap: int | None = None,
        timeout: float | None = None,
        effort: str | None = None,
        candidates: list[ResolvedModel] | None = None,
        compress_input: bool = True,
        cancel_event: asyncio.Event | None = None,
        context: InvocationContext | None = None,
        observer: Any = None,
        logical_call_factory: Any = uuid4,
    ):
        """Stream through the resolved role chain and observed provider boundary."""
        if not role:
            raise ValueError("AI 调用必须显式指定 role")
        chain = (
            await self._resolve_role_chain(role) if candidates is None else candidates
        )
        if not (
            getattr(chain, "candidates", None) if candidates is None else candidates
        ):
            raise AllCandidatesFailedError(f"角色 {role} 无可用 AI 候选模型")
        return self._get_unified_client().stream_with_retry(
            chain,
            messages,
            model=model,
            role=role,
            temperature=temperature,
            tools=tools,
            max_tokens=max_tokens,
            output_token_cap=output_token_cap,
            timeout=timeout,
            context=context or self._context,
            observer=observer or self._observer,
            logical_call_factory=logical_call_factory,
            **({"compress_input": False} if not compress_input else {}),
            **({"cancel_event": cancel_event} if cancel_event is not None else {}),
            **({"effort": effort} if effort is not None else {}),
        )

    async def _call_via_unified(
        self,
        *,
        messages: list[dict[str, Any]],
        model: str,
        temperature: float | None,
        tools: list[dict] | None,
        tool_choice: str | None,
        timeout: float | None,
        max_tokens: int | None,
        output_token_cap: int | None = None,
        role: str,
        thinking: dict | None,
        effort: str | None,
        top_p: float | None,
        top_k: int | None,
        cancel_event: asyncio.Event | None = None,
        context: InvocationContext | None = None,
        observer: Any = None,
        logical_call_factory: Any = uuid4,
        attempt_kind: str | None = None,
        transient_context: TransientModelContext | None = None,
    ) -> Any:
        """解析角色候选链后调用统一客户端 / Resolve and invoke unified client."""
        try:
            chain = await self._resolve_role_chain(role)
        except Exception as exc:
            raise AllCandidatesFailedError(
                f"角色 {role} 候选链解析失败，请检查 AI 账号和角色绑定。"
            ) from exc

        if chain is None or not getattr(chain, "candidates", None):
            raise AllCandidatesFailedError(
                f"角色 {role} 无可用 AI 候选模型，请检查 AI 账号和角色绑定。"
            )

        call_context = context or self._context
        if call_context is not None:
            primary = chain.candidates[0]
            primary_endpoint = primary.endpoint.base_url
            snapshot = RoleConfigSnapshot(
                role=role,
                requested_provider=primary.provider.id,
                requested_model=primary.model.model_id,
                requested_thinking_mode=None,
                candidate_chain=tuple(
                    (candidate.provider.id, candidate.model.model_id)
                    for candidate in chain.candidates
                ),
                account_id=str(
                    getattr(primary, "account_id", None)
                    or getattr(primary.provider, "id", "unknown")
                ),
                protocol_family=getattr(
                    primary.effective_protocol,
                    "value",
                    str(primary.effective_protocol),
                ),
                endpoint_fingerprint=hashlib.sha256(
                    primary_endpoint.encode("utf-8")
                ).hexdigest(),
                config_snapshot_version=1,
                captured_at=now_utc(),
            )
            call_context = replace(call_context, role_snapshot=snapshot)

        return await self._get_unified_client().call_with_retry(
            chain,
            messages,
            model=model,
            tools=tools,
            tool_choice=tool_choice,
            temperature=temperature,
            top_p=top_p,
            top_k=top_k,
            max_tokens=max_tokens,
            output_token_cap=output_token_cap,
            thinking=thinking,
            effort=effort,
            timeout=timeout,
            role=role,
            cancel_event=cancel_event,
            context=call_context,
            observer=observer,
            logical_call_factory=logical_call_factory,
            attempt_kind=attempt_kind,
            **(
                {"transient_context": transient_context}
                if transient_context is not None
                else {}
            ),
        )

    def _get_unified_client(self) -> Any:
        """延迟创建统一客户端 / Lazily create UnifiedAIClient."""
        from backend.core.config import get_settings
        from backend.services.ai_reviewer.unified_client import (
            FallbackConfig,
            UnifiedAIClient,
        )

        settings = get_settings()
        config = FallbackConfig(
            enabled=getattr(settings, "ai_fallback_enabled", True),
            max_candidates=int(getattr(settings, "ai_fallback_max_candidates", 0)),
            max_retries=settings.ai_api_max_retries,
            inactivity_timeout=getattr(settings, "ai_api_timeout_seconds", 120.0),
            initial_retry_delay=settings.ai_api_initial_retry_delay_seconds,
            sticky_candidate=getattr(settings, "ai_fallback_sticky_candidate", False),
        )
        if self._unified_client is None:
            from backend.services.ai_reviewer.compression.unified_compressor import (
                UnifiedContextCompressor,
            )

            if not self._compressor_initialized:
                self._compressor = UnifiedContextCompressor.from_settings()
                self._compressor_initialized = True
            self._unified_client = UnifiedAIClient(
                fallback_config=config,
                observer=self._observer,
                context=self._context,
                logical_call_factory=self._logical_call_factory,
                compressor=self._compressor,
            )
        elif isinstance(self._unified_client, UnifiedAIClient):
            if self._unified_client.fallback_config != config:
                self._unified_client.fallback_config = config
                self._unified_client._last_successful.clear()
        return self._unified_client

    def refresh_runtime_config(self, settings: Any | None = None) -> None:
        """Refresh long-lived compression settings in place.

        A disabled compressor remains owned by this facade.  UnifiedAIClient's
        overflow-recovery path therefore must check ``enabled`` explicitly.
        """
        if not self._compressor_initialized:
            from backend.services.ai_reviewer.compression.unified_compressor import (
                UnifiedContextCompressor,
            )

            self._compressor = UnifiedContextCompressor.from_settings()
            self._compressor_initialized = True
            return
        if settings is None:
            from backend.core.config import get_settings

            settings = get_settings()
        if hasattr(self._compressor, "enabled"):
            self._compressor.enabled = bool(  # type: ignore[attr-defined]
                settings.enable_context_compression
            )
        if hasattr(self._compressor, "threshold"):
            self._compressor.threshold = float(  # type: ignore[attr-defined]
                settings.context_compression_threshold
            )

    async def _resolve_role_chain(self, role: str) -> Any:
        """从账号与角色绑定解析候选链 / Resolve a chain from accounts and roles."""
        from backend.core.ai_protocol.role_config import resolve_role_from_config

        return await resolve_role_from_config(role)

    async def resolve_role_config_snapshot(self, role: str) -> RoleConfigSnapshot:
        """Freeze the resolved candidate chain before creating a Work Unit."""
        chain = await self._resolve_role_chain(role)
        candidates = getattr(chain, "candidates", None) or []
        if not candidates:
            raise AllCandidatesFailedError(f"角色 {role} 无可用 AI 候选模型")
        primary = candidates[0]
        endpoint = primary.endpoint.base_url
        return RoleConfigSnapshot(
            role=role,
            requested_provider=primary.provider.id,
            requested_model=primary.model.model_id,
            requested_thinking_mode=None,
            candidate_chain=tuple(
                (candidate.provider.id, candidate.model.model_id)
                for candidate in candidates
            ),
            account_id=str(getattr(primary, "account_id", None) or primary.provider.id),
            protocol_family=getattr(
                primary.effective_protocol,
                "value",
                str(primary.effective_protocol),
            ),
            endpoint_fingerprint=hashlib.sha256(endpoint.encode("utf-8")).hexdigest(),
            config_snapshot_version=1,
            captured_at=now_utc(),
        )

    async def resolve_role_candidates(self, role: str) -> list[Any]:
        """返回角色完整候选链（含 fallback），解析失败返回空列表。

        vision 等链级能力判定须看全部候选，而非仅 primary——primary 为
        纯文本模型而 fallback 支持 vision 时图片仍应收集。
        """
        try:
            chain = await self._resolve_role_chain(role)
        except Exception as exc:
            logger.warning("解析角色候选失败: role={} err={}", role, exc)
            return []
        candidates = getattr(chain, "candidates", None) if chain is not None else None
        return list(candidates) if candidates else []

    async def resolve_role_primary_candidate(self, role: str) -> Any:
        """返回角色 primary 候选的 ResolvedModel，解析失败返回 None。"""
        try:
            chain = await self._resolve_role_chain(role)
        except Exception as exc:
            logger.warning("解析角色候选失败: role={} err={}", role, exc)
            return None
        return getattr(chain, "primary", None) if chain is not None else None

    async def resolve_role_model_context(
        self, role: str
    ) -> tuple[str | None, int | None]:
        """返回角色 primary 候选的模型 ID 与上下文窗口。"""
        primary = await self.resolve_role_primary_candidate(role)
        if primary is None:
            return None, None
        return primary.model.model_id, primary.model.context_window_tokens
