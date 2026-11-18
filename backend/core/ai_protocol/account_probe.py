"""账号连接探测 / Account connection probing.

为 AI 配置页提供"测试连接"与"获取模型列表"能力：按账号指定的协议族解析端点，
通过对应适配器发起一次模型发现请求，返回可用模型列表或结构化错误。
"""

from __future__ import annotations

from typing import Any

import httpx
from loguru import logger

from backend.core.ai_protocol.endpoint_security import validate_provider_base_url
from backend.core.ai_protocol.errors import AIError
from backend.core.ai_protocol.models import (
    ProtocolFamily,
    ResolvedModel,
    UnifiedMessage,
    UnifiedRequest,
    UnifiedTool,
)
from backend.core.ai_protocol.registry import get_adapter, resolve_account_endpoint
from backend.core.ai_protocol.resolver import _build_metadata
from backend.core.ai_protocol.stream_response import complete_provider_response
from backend.core.ai_providers import get_builtin_provider, provider_declaration_to_dict
from backend.core.config import get_settings
from backend.core.log_sanitizer import sensitive_log_scope

_KEY_OPTIONAL_PROVIDERS = frozenset(
    {"ollama", "vllm", "lmstudio", "custom", "custom-anthropic"}
)


def requires_api_key(provider_id: str) -> bool:
    return provider_id not in _KEY_OPTIONAL_PROVIDERS


async def probe_account(
    *,
    provider_id: str,
    protocol: str,
    api_base: str,
    api_key: str,
    model: str = "",
    timeout: float | None = None,
    verify_model: bool = False,
    verify_tools: bool = True,
) -> dict[str, Any]:
    """测试账号连接并返回可用模型 / Probe an account and return models.

    返回结构：{success, message, models, provider, default_model, context_window_k}。
    与 setup_service.test_ai_api 对齐，便于前端复用。
    """
    # 去除首尾空白或换行
    api_key = api_key.strip()
    model = model.strip()

    if not api_key and requires_api_key(provider_id):
        return {
            "success": False,
            "code": "missing_api_key",
            "message": "API Key 不能为空",
        }

    decl = get_builtin_provider(provider_id)
    try:
        family = ProtocolFamily(protocol) if protocol else decl.family
    except ValueError:
        return {
            "success": False,
            "code": "unsupported_protocol",
            "message": "不支持的 AI 协议",
        }
    if decl.id != provider_id or family not in decl.supported_families():
        return {
            "success": False,
            "code": "unsupported_protocol",
            "message": "厂商不支持所选 AI 协议",
        }
    ok, message = validate_provider_base_url(
        decl.id,
        api_base,
        protocol=protocol,
    )
    if not ok:
        return {"success": False, "code": "invalid_base_url", "message": message}

    endpoint = resolve_account_endpoint(decl, family=family, base_url=api_base)
    if not endpoint.base_url:
        return {
            "success": False,
            "code": "invalid_base_url",
            "message": "请填写 API Base URL",
        }
    adapter = get_adapter(family)
    read_timeout = timeout if timeout is not None else (get_settings().ai_api_timeout_seconds if verify_model else 20.0)

    try:
        with sensitive_log_scope(api_key):
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(read_timeout, connect=min(read_timeout, 10.0)),
                follow_redirects=False,
            ) as client:
                if verify_model:
                    if not model:
                        return {
                            "success": False,
                            "code": "missing_model",
                            "message": "请填写模型 ID",
                        }
                    candidate = ResolvedModel(
                        provider=decl, model=_build_metadata(decl.id, model), credential=api_key,
                        endpoint=endpoint, protocol=family,
                    )
                    response = await complete_provider_response(
                        adapter,
                        client,
                        candidate,
                        UnifiedRequest(
                            model=model,
                            messages=[
                                UnifiedMessage(
                                    role="user",
                                    content=("Call sakura_verify with an empty object to confirm this connection." if verify_tools else "Reply with OK."),
                                )
                            ],
                            max_tokens=256,
                            tools=[
                                UnifiedTool(
                                    name="sakura_verify",
                                    description="Confirm that the model can call an agent tool.",
                                    parameters={
                                        "type": "object",
                                        "properties": {},
                                        "additionalProperties": False,
                                    },
                                )
                            ] if verify_tools else None,
                            tool_choice="sakura_verify" if verify_tools else None,
                        ),
                        timeout=read_timeout,
                    )
                    if verify_tools and not any(
                        call.name == "sakura_verify" for call in response.tool_calls
                    ):
                        return {
                            "success": False,
                            "code": "model_tool_unsupported",
                            "message": "模型未按要求返回工具调用",
                        }
                    if not verify_tools and not response.content.strip():
                        return {"success": False, "code": "empty_response", "message": "模型未返回文本"}
                    return {
                        "success": True,
                        "code": "model_verified",
                        "message": "模型验证通过",
                    }
                discovered = await adapter.list_models(client, endpoint, api_key)
        model_ids = sorted({d.model_id for d in discovered})
        context_window_k: int | None = None
        selected = model or (decl.default_models[0] if decl.default_models else "")
        if selected:
            for d in discovered:
                if d.model_id == selected and d.context_window_tokens:
                    ctx = d.context_window_tokens
                    context_window_k = max(1, round(ctx / 1000)) if ctx > 2000 else ctx
                    break
        return {
            "success": True,
            "message": f"连接成功，可用模型 {len(model_ids)} 个",
            "models": model_ids,
            "provider": provider_declaration_to_dict(decl),
            "default_model": selected,
            "context_window_k": context_window_k,
        }
    except AIError as exc:
        if exc.category.value == "auth_invalid":
            return {
                "success": False,
                "code": "auth_invalid",
                "message": (
                    "API 鉴权失败：上游拒绝了当前凭证，请检查 API Key 是否过期、"
                    "令牌权限/渠道是否可用，以及 API Base URL 是否正确"
                ),
            }
        if exc.category.value == "network":
            return {
                "success": False,
                "code": "network",
                "message": "无法连接到 API 服务，请检查 API Base URL",
            }
        logger.bind(
            provider=decl.id, protocol=family.value, upstream_status=exc.status_code
        ).debug("AI provider probe failed: category={}", exc.category.value)
        return {
            "success": False,
            "code": exc.category.value,
            "message": "AI 请求失败，请检查模型与接口配置",
        }
    except Exception as exc:
        logger.bind(provider=decl.id, protocol=family.value).debug(
            "AI provider probe failed: type={}", type(exc).__name__
        )
        return {
            "success": False,
            "code": "probe_failed",
            "message": "AI 请求失败，请检查接口配置",
        }


__all__ = ["probe_account"]
