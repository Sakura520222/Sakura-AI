"""Google Gemini 原生协议适配器 / Google Gemini native protocol adapter.

直接用 httpx 调用 Generative Language API，避免引入 google-generativeai 依赖。
Calls the Generative Language API directly via httpx, avoiding a hard
dependency on google-generativeai.

鉴权: x-goog-api-key 查询参数或 Header
端点: POST /v1beta/models/{model}:generateContent
      POST /v1beta/models/{model}:streamGenerateContent
      GET /v1beta/models
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Iterator
from typing import Any
from uuid import uuid4

import httpx
from loguru import logger

from backend.core.ai_protocol.adapters.base import ProtocolAdapter
from backend.core.ai_protocol.errors import AIError, classify_context_overflow
from backend.core.ai_protocol.gemini_continuation import (
    GeminiRoute,
    gemini_request_redactions,
    get_gemini_route,
)
from backend.core.ai_protocol.models import (
    AIErrorCategory,
    ModelCapabilitySet,
    ModelDiscoveryResult,
    ProtocolFamily,
    ResolvedEndpoint,
    StopReason,
    UnifiedMessage,
    UnifiedRequest,
    UnifiedResponse,
    UnifiedStreamEvent,
    UnifiedTool,
    UnifiedToolCall,
    UnifiedUsage,
    safe_provider_event_metadata,
    usage_from_mapping,
)
from backend.core.ai_protocol.stream_response import response_events
from backend.core.log_context import provider_log_fields, traced_operation

# Gemini finishReason → 归一化 / Gemini finishReason → normalized
_GEMINI_STOP_MAP: dict[str, StopReason] = {
    "STOP": StopReason.END_TURN,
    "MAX_TOKENS": StopReason.MAX_TOKENS,
    "SAFETY": StopReason.REFUSAL,
    "RECITATION": StopReason.REFUSAL,
    "LANGUAGE": StopReason.REFUSAL,
    "BLOCKLIST": StopReason.REFUSAL,
    "PROHIBITED_CONTENT": StopReason.REFUSAL,
    "SPII": StopReason.REFUSAL,
    "IMAGE_SAFETY": StopReason.REFUSAL,
    "IMAGE_PROHIBITED_CONTENT": StopReason.REFUSAL,
    "IMAGE_RECITATION": StopReason.REFUSAL,
    "ESCALATION": StopReason.REFUSAL,
}


def _reported_stop(
    payload: dict[str, Any], candidate: dict[str, Any]
) -> StopReason | None:
    feedback = payload.get("promptFeedback")
    if isinstance(feedback, dict):
        blocked = feedback.get("blockReason")
        if (
            isinstance(blocked, str)
            and blocked
            and blocked != "BLOCK_REASON_UNSPECIFIED"
        ):
            return StopReason.REFUSAL
    finish = candidate.get("finishReason")
    if not finish or finish == "FINISH_REASON_UNSPECIFIED":
        return None
    return _GEMINI_STOP_MAP.get(str(finish), StopReason.END_TURN)


class GeminiNativeAdapter(ProtocolAdapter):
    """Google Gemini generateContent 原生适配器 / Gemini native adapter."""

    family = ProtocolFamily.GEMINI_NATIVE

    def build_headers(
        self, credential: str, endpoint: ResolvedEndpoint
    ) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        headers.update(endpoint.extra_headers)
        return headers

    @staticmethod
    def _with_key(url: str, credential: str) -> str:
        sep = "&" if "?" in url else "?"
        return f"{url}{sep}key={credential}"

    @staticmethod
    def resolve_generate_url(endpoint: ResolvedEndpoint, model: str) -> str:
        return f"{endpoint.base_url}models/{model}:generateContent"

    @staticmethod
    def resolve_stream_url(endpoint: ResolvedEndpoint, model: str) -> str:
        return f"{endpoint.base_url}models/{model}:streamGenerateContent"

    @staticmethod
    def resolve_models_url(endpoint: ResolvedEndpoint) -> str:
        return f"{endpoint.base_url}models"

    # ------------------------------------------------------------------
    # 模型发现 / Model discovery
    # ------------------------------------------------------------------
    async def list_models(
        self,
        client: httpx.AsyncClient,
        endpoint: ResolvedEndpoint,
        credential: str,
    ) -> list[ModelDiscoveryResult]:
        url = self._with_key(self.resolve_models_url(endpoint), credential)
        resp = await self._get(client, url, endpoint)
        payload = self.parse_json_response(
            resp,
            endpoint,
            operation="Gemini 模型列表请求",
            allow_list=True,
        )
        return self._parse_model_list(payload)

    async def fetch_model_metadata(
        self,
        client: httpx.AsyncClient,
        endpoint: ResolvedEndpoint,
        credential: str,
        model_id: str,
    ) -> ModelDiscoveryResult | None:
        url = self._with_key(f"{endpoint.base_url}models/{model_id}", credential)
        try:
            resp = await self._get(client, url, endpoint)
            payload = self.parse_json_response(
                resp,
                endpoint,
                operation="Gemini 模型详情请求",
            )
        except AIError as exc:  # type: ignore[name-defined]
            logger.debug("Gemini 模型详情获取失败: model={} err={}", model_id, exc)
            return None
        return self._parse_model_detail(payload, model_id)

    @staticmethod
    def _parse_model_list(payload: Any) -> list[ModelDiscoveryResult]:
        raw = payload.get("models") if isinstance(payload, dict) else None
        if raw is None and isinstance(payload, list):
            raw = payload
        raw = raw or []
        results: list[ModelDiscoveryResult] = []
        for item in raw:
            if isinstance(item, dict):
                name = str(item.get("name") or "").removeprefix("models/")
                display = str(item.get("displayName") or name)
                ctx, max_out = GeminiNativeAdapter._extract_limits(item)
                if name:
                    results.append(
                        ModelDiscoveryResult(
                            model_id=name,
                            display_name=display,
                            context_window_tokens=ctx,
                            max_output_tokens=max_out,
                        )
                    )
        results.sort(key=lambda x: x.model_id)
        return results

    @staticmethod
    def _parse_model_detail(payload: Any, model_id: str) -> ModelDiscoveryResult | None:
        if not isinstance(payload, dict):
            return None
        name = str(payload.get("name") or model_id).removeprefix("models/")
        ctx, max_out = GeminiNativeAdapter._extract_limits(payload)
        return ModelDiscoveryResult(
            model_id=name,
            display_name=str(payload.get("displayName") or name),
            context_window_tokens=ctx,
            max_output_tokens=max_out,
        )

    @staticmethod
    def _extract_limits(payload: dict[str, Any]) -> tuple[int | None, int | None]:
        ctx = None
        max_out = None
        ic = payload.get("inputTokenLimit")
        oc = payload.get("outputTokenLimit")
        if isinstance(ic, (int, float)) and ic > 0:
            ctx = int(ic)
        if isinstance(oc, (int, float)) and oc > 0:
            max_out = int(oc)
        return ctx, max_out

    # ------------------------------------------------------------------
    # 请求序列化 / Request serialization
    # ------------------------------------------------------------------
    def serialize_request(self, request: UnifiedRequest) -> dict[str, Any]:
        """Signature-free projection used by Activity and request previews."""
        return self._request_body(request, route=None)

    def _request_body(
        self, request: UnifiedRequest, *, route: GeminiRoute | None
    ) -> dict[str, Any]:
        system, messages = self._split_system(request)
        body: dict[str, Any] = {
            "contents": self._serialize_contents(messages, route),
        }
        if system:
            body["systemInstruction"] = {"parts": [{"text": system}]}
        gen_config: dict[str, Any] = {
            "maxOutputTokens": request.max_tokens,
        }
        if request.temperature is not None:
            gen_config["temperature"] = request.temperature
        if request.top_p is not None:
            gen_config["topP"] = request.top_p
        if request.top_k is not None:
            gen_config["topK"] = request.top_k
        if request.tools:
            body["tools"] = [
                {
                    "functionDeclarations": [
                        self._serialize_tool(t) for t in request.tools
                    ]
                }
            ]
        if request.tool_choice:
            fc = self._serialize_tool_choice(request.tool_choice)
            if fc is not None:
                body["toolConfig"] = fc
        body["generationConfig"] = gen_config
        return body

    @staticmethod
    def _split_system(
        request: UnifiedRequest,
    ) -> tuple[str, list[UnifiedMessage]]:
        system_parts: list[str] = []
        other: list[UnifiedMessage] = []
        for msg in request.messages:
            if msg.role == "system":
                if msg.content:
                    system_parts.append(msg.content)
            else:
                other.append(msg)
        if request.system and request.system not in system_parts:
            system_parts.insert(0, request.system)
        return "\n\n".join(system_parts), other

    @classmethod
    def _serialize_contents(
        cls,
        messages: list[UnifiedMessage],
        route: GeminiRoute | None,
    ) -> list[dict[str, Any]]:
        if route is None:
            return [cls._serialize_message(message) for message in messages]
        contents = []
        matched: dict[str, dict[str, Any]] = {}
        previous_tool_is_native = False
        for message in messages:
            if message.role != "tool":
                matched.clear()
            content = cls._serialize_message(message, route=route, matched=matched)
            native_tool = message.role == "tool" and message.tool_call_id in matched
            if native_tool and previous_tool_is_native:
                contents[-1]["parts"].extend(content["parts"])
            else:
                contents.append(content)
            previous_tool_is_native = native_tool
        return contents

    @staticmethod
    def _serialize_message(
        message: UnifiedMessage,
        *,
        route: GeminiRoute | None = None,
        matched: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        role = "model" if message.role == "assistant" else "user"
        # 工具结果 / function response
        if message.role == "tool":
            try:
                parsed = json.loads(message.content or "{}")
            except json.JSONDecodeError, TypeError:
                parsed = {"result": message.content or ""}
            native = matched.get(message.tool_call_id) if matched else None
            function = native["functionCall"] if native else None
            reply = {
                "name": function["name"]
                if function
                else message.name or message.tool_call_id or "tool",
                "response": parsed,
            }
            if function and function.get("id"):
                reply["id"] = function["id"]
            return {"role": "user", "parts": [{"functionResponse": reply}]}
        # assistant 工具调用 / function call parts
        if message.role == "assistant" and message.tool_calls:
            parts: list[dict[str, Any]] = []
            if message.content:
                parts.append({"text": message.content})
            for tc in message.tool_calls:
                original = route.lookup(tc) if route is not None else None
                if original is not None and matched is not None:
                    matched[tc.id] = original
                    parts.append(original)
                    continue
                try:
                    args = json.loads(tc.arguments) if tc.arguments else {}
                except json.JSONDecodeError, TypeError:
                    args = {"raw": tc.arguments}
                parts.append({"functionCall": {"name": tc.name, "args": args}})
            return {"role": role, "parts": parts}
        # 多模态消息：text parts + inlineData parts / multimodal parts
        if message.images and message.role != "tool":
            parts: list[dict[str, Any]] = []
            if message.content:
                parts.append({"text": message.content})
            for image in message.images:
                if image.data:
                    parts.append(
                        {
                            "inlineData": {
                                "mimeType": image.media_type or "image/png",
                                "data": image.data,
                            }
                        }
                    )
                elif image.url:
                    parts.append({"fileData": {"fileUri": image.url}})
            if parts:
                return {"role": role, "parts": parts}
        return {
            "role": role,
            "parts": [{"text": message.content or ""}],
        }

    @staticmethod
    def _serialize_tool(tool: UnifiedTool) -> dict[str, Any]:
        return {
            "name": tool.name,
            "description": tool.description,
            "parameters": tool.parameters,
        }

    @staticmethod
    def _serialize_tool_choice(choice: str) -> dict[str, Any] | None:
        if choice in ("auto",):
            return {"functionCallingConfig": {"mode": "AUTO"}}
        if choice in ("none",):
            return {"functionCallingConfig": {"mode": "NONE"}}
        if choice in ("required", "any"):
            return {"functionCallingConfig": {"mode": "ANY"}}
        if choice not in ("", "auto"):
            return {
                "functionCallingConfig": {
                    "mode": "ANY",
                    "allowedFunctionNames": [choice],
                }
            }
        return None

    # ------------------------------------------------------------------
    # 响应反序列化 / Response deserialization
    # ------------------------------------------------------------------
    def parse_response(
        self,
        payload: dict[str, Any],
        raw: Any,
        request_model: str,
        *,
        route: GeminiRoute | None = None,
    ) -> UnifiedResponse:
        candidates = payload.get("candidates") or []
        candidate = candidates[0] if candidates else {}
        text_parts: list[str] = []
        tool_calls: list[UnifiedToolCall] = []
        stop_reason = _reported_stop(payload, candidate) or StopReason.END_TURN
        if stop_reason is not StopReason.REFUSAL:
            parts = candidate.get("content", {}).get("parts") or []
            for part in parts:
                if "text" in part:
                    if part.get("thought") is not True:
                        text_parts.append(part["text"])
                elif "functionCall" in part:
                    tool_calls.append(self._parse_tool_part(part, route))
        usage = self._parse_usage(payload.get("usageMetadata"))
        return UnifiedResponse(
            content="".join(text_parts),
            tool_calls=tool_calls,
            stop_reason=stop_reason,
            usage=usage,
            raw=raw if route is None else None,
        )

    @staticmethod
    def _parse_tool_part(
        part: dict[str, Any],
        route: GeminiRoute | None,
        *,
        streaming: bool = False,
    ) -> UnifiedToolCall:
        function = part["functionCall"]
        name = function.get("name") or ""
        identifier = function.get("id")
        if not identifier:
            identifier = (
                f"call_{uuid4().hex}"
                if streaming or route is not None
                else f"call_{name}"
            )
        try:
            arguments = json.dumps(function.get("args") or {}, ensure_ascii=False)
        except TypeError, ValueError:
            arguments = "{}"
        call = UnifiedToolCall(id=identifier, name=name, arguments=arguments)
        if route is not None:
            route.remember(call, part)
        return call

    @staticmethod
    def _parse_usage(raw: Any) -> UnifiedUsage:
        if not isinstance(raw, dict):
            return UnifiedUsage()
        usage = usage_from_mapping(
            {
                "input_tokens": raw.get("promptTokenCount"),
                "output_tokens": raw.get("candidatesTokenCount"),
                "cached_tokens": raw.get("cachedContentTokenCount"),
                "reasoning_tokens": raw.get("thoughtsTokenCount"),
            }
        )
        usage.raw_usage = {
            key: raw[key]
            for key in (
                "promptTokenCount",
                "candidatesTokenCount",
                "cachedContentTokenCount",
                "thoughtsTokenCount",
                "totalTokenCount",
            )
            if type(raw.get(key)) is int and raw[key] >= 0
        }
        return usage

    # ------------------------------------------------------------------
    # HTTP / chat / stream
    # ------------------------------------------------------------------
    async def _get(
        self,
        client: httpx.AsyncClient,
        url: str,
        endpoint: ResolvedEndpoint,
    ) -> httpx.Response:
        headers = self.build_headers("", endpoint)
        try:
            resp = await client.get(url, headers=headers, timeout=15)
        except httpx.HTTPError as exc:
            raise self.raise_error(
                AIErrorCategory.NETWORK,
                f"Gemini 请求失败: {exc}",
                provider=endpoint.base_url,
                cause=exc,
            )
        self._raise_for_status(resp, endpoint)
        return resp

    def reported_error_usage(self, body: Any) -> UnifiedUsage | None:
        raw = body.get("usageMetadata") if isinstance(body, dict) else None
        return self._parse_usage(raw) if isinstance(raw, dict) else None

    def _raise_for_status(
        self, resp: httpx.Response, endpoint: ResolvedEndpoint
    ) -> None:
        if resp.status_code < 400:
            return
        try:
            body = resp.json()
        except Exception:
            body = resp.text
        category, message = self.translate_error(resp.status_code, body)
        raise self.raise_error(
            category,
            message,
            status_code=resp.status_code,
            provider=endpoint.base_url,
            usage=self.reported_error_usage(body),
        )

    def translate_error(
        self, status_code: int, body: Any
    ) -> tuple[AIErrorCategory, str]:
        message = self._extract_error_message(body)
        message_lower = (message or "").lower()
        if status_code == 401:
            # Gemini 的 401 一律视为 API key 无效
            return AIErrorCategory.AUTH_INVALID, message
        if status_code == 403:
            return AIErrorCategory.PERMISSION_DENIED, message
        if status_code == 404:
            return AIErrorCategory.MODEL_NOT_FOUND, message or "模型或端点不存在"
        if status_code == 400:
            if classify_context_overflow(message_lower):
                return AIErrorCategory.CONTEXT_OVERFLOW, message
            return AIErrorCategory.BAD_REQUEST, message
        if status_code == 429:
            return AIErrorCategory.RATE_LIMITED, message or "速率限制"
        if status_code == 503:
            return AIErrorCategory.OVERLOADED, message or "上游过载"
        if status_code >= 500:
            return AIErrorCategory.SERVER_ERROR, message
        return AIErrorCategory.UNKNOWN, message or f"HTTP {status_code}"

    @staticmethod
    def _extract_error_message(body: Any) -> str:
        if isinstance(body, dict):
            err = body.get("error")
            if isinstance(err, dict):
                return str(err.get("message") or err)
            if isinstance(err, str):
                return err
            return str(body.get("message") or body)
        if isinstance(body, str):
            return body
        return ""

    @traced_operation(
        provider_log_fields, events=True, redactions=gemini_request_redactions
    )
    async def chat(
        self,
        client: httpx.AsyncClient,
        endpoint: ResolvedEndpoint,
        credential: str,
        request: UnifiedRequest,
        *,
        timeout: float | None = None,
    ) -> UnifiedResponse:
        base = self.resolve_generate_url(endpoint, request.model)
        url = self._with_key(base, credential)
        route = get_gemini_route(request, endpoint, credential)
        body = self._request_body(request, route=route)
        headers = self.build_headers(credential, endpoint)
        try:
            resp = await client.post(
                url, json=body, headers=headers, timeout=self.transport_timeout(timeout)
            )
        except httpx.HTTPError as exc:
            raise self.raise_error(
                AIErrorCategory.NETWORK,
                f"Gemini chat 请求失败: {exc}",
                provider=endpoint.base_url,
                model=request.model,
                cause=exc,
            )
        self._raise_for_status(resp, endpoint)
        payload = self.parse_json_response(
            resp,
            endpoint,
            model=request.model,
            operation="Gemini chat 请求",
        )
        return self._parse_http_answer(
            payload, resp, endpoint, request.model, route=route
        )

    def _reject_refusal(
        self,
        reason: StopReason | None,
        usage: UnifiedUsage | None,
        endpoint: ResolvedEndpoint,
        model: str,
    ) -> None:
        if reason is StopReason.REFUSAL:
            raise self.raise_error(
                AIErrorCategory.REFUSAL,
                "Gemini 安全拒绝 / safety refusal",
                provider=endpoint.base_url,
                model=model,
                usage=usage,
            )

    def _parse_http_answer(
        self,
        payload: dict[str, Any],
        raw: Any,
        endpoint: ResolvedEndpoint,
        model: str,
        *,
        route: GeminiRoute | None,
    ) -> UnifiedResponse:
        response = self.parse_response(
            payload, raw=raw, request_model=model, route=route
        )
        self._reject_refusal(response.stop_reason, response.usage, endpoint, model)
        if not response.content and not response.tool_calls:
            raise self.raise_error(
                AIErrorCategory.EMPTY_RESPONSE,
                "Gemini 端点返回空响应",
                provider=endpoint.base_url,
                model=model,
                usage=response.usage,
            )
        return response

    @traced_operation(
        provider_log_fields, events=True, redactions=gemini_request_redactions
    )
    async def stream(
        self,
        client: httpx.AsyncClient,
        endpoint: ResolvedEndpoint,
        credential: str,
        request: UnifiedRequest,
        *,
        timeout: float | None = None,
    ) -> AsyncIterator[UnifiedStreamEvent]:
        base = self.resolve_stream_url(endpoint, request.model)
        url = self._with_key(
            f"{base}?alt=sse" if "?" not in base else f"{base}&alt=sse",
            credential,
        )
        route = get_gemini_route(request, endpoint, credential)
        body = self._request_body(request, route=route)
        headers = self.build_headers(credential, endpoint)
        headers["Accept"] = "text/event-stream"
        try:
            async with client.stream(
                "POST",
                url,
                json=body,
                headers=headers,
                timeout=self.transport_timeout(timeout),
            ) as resp:
                if self.accepts_json_stream_fallback(resp, request):
                    await resp.aread()
                    payload = self.parse_json_response(
                        resp, endpoint, model=request.model
                    )
                    for event in response_events(
                        self._parse_http_answer(
                            payload, resp, endpoint, request.model, route=route
                        )
                    ):
                        yield event
                    return
                if (
                    not 200 <= resp.status_code < 300
                    or "text/event-stream"
                    not in resp.headers.get("content-type", "").lower()
                ):
                    # httpx streaming responses must be read before JSON error
                    # parsing can retain authoritative returned Usage.
                    await resp.aread()
                self.ensure_sse_response(
                    resp,
                    endpoint,
                    model=request.model,
                    operation="Gemini stream 请求",
                )
                ended = False
                async for line in resp.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    try:
                        chunk = json.loads(data)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(chunk, dict):
                        continue
                    if chunk.get("error"):
                        raise self.raise_error(
                            AIErrorCategory.SERVER_ERROR, "Gemini provider reported a streaming failure",
                            provider=endpoint.base_url, model=request.model, usage_complete=False,
                        )
                    has_terminal_usage = False
                    for event in self._parse_stream_chunk(chunk, route=route):
                        self._reject_refusal(
                            event.stop_reason, event.usage, endpoint, request.model
                        )
                        ended = ended or event.type == "done"
                        has_terminal_usage = ended and event.usage is not None and bool(event.usage.reported_fields)
                        yield event
                    if has_terminal_usage:
                        break
                self.require_stream_completion(ended, endpoint, request)
        except httpx.HTTPError as exc:
            raise self.raise_error(
                AIErrorCategory.NETWORK,
                f"Gemini stream 请求失败: {exc}",
                provider=endpoint.base_url,
                model=request.model,
                cause=exc,
                usage_complete=False,
            )

    @staticmethod
    def _parse_stream_chunk(
        chunk: dict[str, Any],
        *,
        route: GeminiRoute | None = None,
    ) -> Iterator[UnifiedStreamEvent]:
        candidates = chunk.get("candidates") or []
        candidate = candidates[0] if candidates else {}
        finish_reason = _reported_stop(chunk, candidate)
        usage = chunk.get("usageMetadata")
        if finish_reason is not StopReason.REFUSAL:
            parts = candidate.get("content", {}).get("parts") or []
            for part in parts:
                thought = part.get("thought")
                signature = part.get("thoughtSignature")
                if isinstance(thought, bool) and thought:
                    if isinstance(part.get("text"), str) and part["text"]:
                        yield UnifiedStreamEvent(
                            type="reasoning_delta",
                            text=part["text"],
                            reasoning_availability="provider_exposed",
                            provider_event_metadata=safe_provider_event_metadata(
                                {"event": "candidate.content.part", "item_type": "thought"}
                            ),
                        )
                    else:
                        yield UnifiedStreamEvent(
                            type="reasoning_start",
                            text=None,
                            reasoning_availability="omitted",
                            provider_event_metadata=safe_provider_event_metadata(
                                {"event": "candidate.content.part", "item_type": "thought"}
                            ),
                        )
                if signature is not None:
                    yield UnifiedStreamEvent(
                        type="reasoning_end",
                        text=None,
                        reasoning_availability="encrypted_opaque",
                        provider_event_metadata=safe_provider_event_metadata(
                            {
                                "event": "candidate.content.part",
                                "item_type": "thoughtSignature",
                                "signature_present": True,
                                "encrypted": True,
                            }
                        ),
                    )
                if not thought and isinstance(part.get("text"), str):
                    yield UnifiedStreamEvent(type="text_delta", text=part["text"])
                if "functionCall" in part:
                    yield UnifiedStreamEvent(
                        type="tool_call_start",
                        tool_call=GeminiNativeAdapter._parse_tool_part(
                            part, route, streaming=True
                        ),
                        tool_arguments_complete=True,
                    )
        if finish_reason is not None:
            yield UnifiedStreamEvent(
                type="done",
                usage=GeminiNativeAdapter._parse_usage(usage) if usage else None,
                stop_reason=finish_reason,
            )
        elif usage:
            yield UnifiedStreamEvent(type="usage", usage=GeminiNativeAdapter._parse_usage(usage))

    def supports_capability(self, capability: ModelCapabilitySet) -> bool:
        # Gemini 原生支持 tools / streaming / vision；不支持 reasoning_content
        return True
