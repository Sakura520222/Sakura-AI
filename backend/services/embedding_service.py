"""Metered retrieval requests from the shared model catalog."""

import math
import threading
from typing import Any
from uuid import uuid4

import httpx
from loguru import logger
from openai import AsyncOpenAI

from backend.core.ai_protocol.adapters.base import ProtocolAdapter
from backend.core.ai_protocol.models import ResolvedModel
from backend.core.ai_protocol.role_config import (
    ROLE_EMBEDDING,
    ROLE_RERANK,
    resolve_auxiliary_model,
)
from backend.core.config import get_settings
from backend.core.log_sanitizer import sanitize_exception_text, sensitive_log_scope
from backend.services.activity_observability.contracts import InvocationContext
from backend.services.ai_usage_service import ProviderUsageMeter, is_billing_failure

# 嵌入文本最大字符数（防御性兜底，确保不超过 BGE-M3 的 8192 token 限制）
# 中文约 1 token ≈ 1.5 字符，8000 字符 ≈ 5300 tokens，留足余量
MAX_EMBEDDING_CHARS = 8000


class EmbeddingService:
    """嵌入服务

    将文本转换为向量嵌入，支持多种提供商。
    """

    def __init__(
        self, *, observer: Any = None, context: InvocationContext | None = None
    ):
        """初始化服务；observer/context 仅用于可选真实发送观察。"""
        self._observer = observer
        self._context = context
        self.client = None
        self._client_config = None
        self._retired_clients = []

    def _refresh_client(self, candidate: ResolvedModel):
        read_timeout = get_settings().ai_api_timeout_seconds
        config = (
            candidate.account_id,
            candidate.endpoint.base_url,
            candidate.credential,
            read_timeout,
        )
        if self._client_config != config:
            with sensitive_log_scope(candidate.credential):
                client = AsyncOpenAI(
                    base_url=candidate.endpoint.base_url,
                    api_key=candidate.credential or "unused",
                    max_retries=0,
                    timeout=ProtocolAdapter.transport_timeout(read_timeout),
                )
            if self.client is not None:
                self._retired_clients.append(self.client)
            self.client = client
            self._client_config = config
        return self.client

    async def embed_texts(
        self,
        texts: list[str],
        *,
        context: InvocationContext | None = None,
        observer: Any = None,
        logical_call_id: str | None = None,
    ) -> list[list[float]]:
        """批量生成文本嵌入向量

        Args:
            texts: 文本列表

        Returns:
            嵌入向量列表，每个向量是一个 float 数组
        """
        if not texts:
            return []

        active_context = context or self._context
        active_observer = observer or self._observer
        active_logical_call_id = logical_call_id or str(uuid4())
        if active_context is not None and active_observer is None:
            raise ValueError("InvocationContext requires an observer")
        if active_observer is not None:
            active_observer.context = active_context
        try:
            candidate = await resolve_auxiliary_model(ROLE_EMBEDDING)
            if candidate is None:
                raise ValueError("Configure an embedding model in the AI Model Center")
            return await self._embed_via_openai_api(
                texts,
                candidate=candidate,
                client=self._refresh_client(candidate),
                observer=active_observer,
                context=active_context,
                logical_call_id=active_logical_call_id,
            )
        except Exception as e:
            logger.error("生成嵌入向量失败: type={}", type(e).__name__)
            raise

    @staticmethod
    def _truncate_text(text: str, max_chars: int = MAX_EMBEDDING_CHARS) -> str:
        """截断超长文本（防御性兜底，优先在段落边界截断）"""
        if len(text) <= max_chars:
            return text
        truncated = text[:max_chars]
        last_break = truncated.rfind("\n\n")
        if last_break > max_chars * 0.7:
            truncated = truncated[:last_break]
        return truncated

    async def _embed_via_openai_api(
        self,
        texts: list[str],
        *,
        candidate: ResolvedModel,
        client: AsyncOpenAI,
        observer: Any = None,
        context: InvocationContext | None = None,
        logical_call_id: str | None = None,
    ) -> list[list[float]]:
        """Use one immutable catalog route across all batches."""
        provider_id = candidate.provider.id
        model_id = candidate.model.model_id
        try:
            settings = get_settings()
            batch_size = settings.embedding_batch_size
            all_embeddings = []

            # 分批处理（API 有批次大小限制）
            total_batches = (len(texts) + batch_size - 1) // batch_size
            for i in range(0, len(texts), batch_size):
                batch = [self._truncate_text(t) for t in texts[i : i + batch_size]]
                batch_num = i // batch_size + 1

                logger.debug(
                    f"正在处理批次 {batch_num}/{total_batches}: {len(batch)} 个文本"
                )

                with sensitive_log_scope(candidate.credential):
                    async with ProviderUsageMeter(
                        provider_id=provider_id,
                        account_id=candidate.account_id,
                        model_id=model_id,
                        protocol_family="openai-compatible",
                        call_kind="embedding",
                        role="embedding",
                        logical_call_id=logical_call_id or str(uuid4()),
                        input_only=True,
                        token_usage_supported=candidate.model.capabilities.token_usage,
                    ) as usage_meter:
                        if observer is not None and context is not None:
                            response, _ = await observer.send_embedding(
                                lambda batch=batch: client.embeddings.create(
                                    model=model_id,
                                    input=batch,
                                ),
                                logical_call_id=logical_call_id or str(uuid4()),
                                requested={
                                    "provider_id": provider_id,
                                    "account_id": candidate.account_id,
                                    "model_id": model_id,
                                    "protocol_family": "openai-compatible",
                                    "endpoint_url": candidate.endpoint.base_url,
                                },
                                effective={
                                    "provider_id": provider_id,
                                    "account_id": candidate.account_id,
                                    "model_id": model_id,
                                    "protocol_family": "openai-compatible",
                                    "endpoint_url": candidate.endpoint.base_url,
                                },
                            )
                        else:
                            response = await client.embeddings.create(
                                model=model_id,
                                input=batch,
                            )

                        usage_meter.usage = getattr(response, "usage", None)
                        data = getattr(response, "data", None)
                        if not isinstance(data, list) or len(data) != len(batch):
                            raise ValueError("Malformed embedding batch count")
                        batch_embeddings = []
                        dimensions = (
                            len(all_embeddings[0])
                            if all_embeddings
                            else (candidate.model.embedding_dimensions or None)
                        )
                        for item in data:
                            vector = getattr(item, "embedding", None)
                            if (
                                not isinstance(vector, list)
                                or not vector
                                or any(
                                    type(value) not in (float, int)
                                    or not math.isfinite(value)
                                    for value in vector
                                )
                                or (
                                    dimensions is not None and len(vector) != dimensions
                                )
                            ):
                                raise ValueError("Malformed embedding vector")
                            dimensions = len(vector)
                            batch_embeddings.append(vector)
                all_embeddings.extend(batch_embeddings)

            logger.debug("成功生成 {} 个嵌入向量", len(all_embeddings))
            return all_embeddings

        except Exception as e:
            logger.error(
                "Embedding API 请求失败 (provider={}, model={}): type={}",
                provider_id,
                model_id,
                type(e).__name__,
            )
            raise

    async def embed_query(
        self,
        query: str,
        *,
        context: InvocationContext | None = None,
        observer: Any = None,
        logical_call_id: str | None = None,
    ) -> list[float]:
        """生成查询文本的嵌入向量

        Args:
            query: 查询文本
            context: 可选的无 transcript InvocationContext
            observer: 可选的真实发送观察器

        Returns:
            嵌入向量
        """
        embeddings = await self.embed_texts(
            [query],
            context=context,
            observer=observer,
            logical_call_id=logical_call_id,
        )
        return embeddings[0] if embeddings else []

    async def close(self):
        """关闭客户端连接，释放资源"""
        clients = [self.client, *self._retired_clients]
        for client in clients:
            if client and hasattr(client, "close"):
                await client.close()
        self._retired_clients.clear()
        logger.debug("嵌入服务客户端已关闭")


class RerankerService:
    """Rerank using the account's compatible /rerank endpoint."""

    def __init__(self):
        """初始化重排序服务"""
        self.client = None
        self._client_config = None
        self._retired_clients = []

    def _refresh_client(self, candidate: ResolvedModel):
        read_timeout = get_settings().ai_api_timeout_seconds
        config = (
            candidate.account_id,
            candidate.endpoint.base_url,
            candidate.credential,
            read_timeout,
        )
        if self._client_config != config:
            with sensitive_log_scope(candidate.credential):
                client = httpx.AsyncClient(
                    base_url=candidate.endpoint.base_url,
                    headers={"Authorization": f"Bearer {candidate.credential}"}
                    if candidate.credential
                    else {},
                    timeout=ProtocolAdapter.transport_timeout(read_timeout),
                    follow_redirects=False,
                )
            if self.client is not None:
                self._retired_clients.append(self.client)
            self.client = client
            self._client_config = config
        return self.client

    async def rerank(
        self,
        query: str,
        docs: list[dict[str, Any]],
        top_k: int | None = None,
        score_threshold: float | None = None,
        *,
        strict: bool = False,
    ) -> list[dict[str, Any]]:
        """对检索结果重新排序

        Args:
            query: 查询文本
            docs: 待重排序的文档列表
            top_k: 返回前 K 个结果（默认使用配置值）
            score_threshold: 相似度阈值（默认使用配置值）
            strict: 配置的提供商失败、不可用或返回无效结果时抛出异常；
                    显式禁用提供商仍返回原结果。默认保留 RAG 的回退行为。

        Returns:
            重排序后的文档列表，如果所有文档都低于阈值，返回空列表
        """
        if not docs:
            return []

        settings = get_settings()
        # 使用配置的默认值
        top_k = settings.rerank_top_k if top_k is None else top_k
        score_threshold = (
            settings.rerank_score_threshold
            if score_threshold is None
            else score_threshold
        )

        try:
            candidate = await resolve_auxiliary_model(ROLE_RERANK)
            if candidate is None:
                return docs[:top_k]
            return await self._rerank_request(
                query,
                docs,
                top_k,
                score_threshold,
                candidate=candidate,
                client=self._refresh_client(candidate),
                strict=strict,
            )

        except Exception as e:
            if is_billing_failure(e):
                raise
            if strict:
                raise
            logger.opt(exception=e).warning(
                "Configured reranker unavailable; keeping original results"
            )
            return docs[:top_k]

    async def _rerank_request(
        self,
        query: str,
        docs: list[dict[str, Any]],
        top_k: int,
        score_threshold: float,
        *,
        candidate: ResolvedModel,
        client: httpx.AsyncClient,
        strict: bool = False,
    ) -> list[dict[str, Any]]:
        """Validate rankings within the metered provider attempt."""
        try:
            if strict:
                if type(top_k) is not int or top_k <= 0:
                    raise ValueError("Invalid strict reranker top_k")
                # Invalid policy must not turn valid provider results into an
                # authoritative empty set or incur a request before failing.
                if (
                    type(score_threshold) not in (float, int)
                    or not 0 <= score_threshold <= 1
                    or not math.isfinite(score_threshold)
                ):
                    raise ValueError("Invalid strict reranker score_threshold")
            # 提取文档内容
            texts = [doc["content"] for doc in docs]
            top_n = min(top_k, len(texts))

            # 调用 Rerank API
            logical_call_id = str(uuid4())
            with sensitive_log_scope(candidate.credential):
                async with ProviderUsageMeter(
                    provider_id=candidate.provider.id,
                    account_id=candidate.account_id,
                    model_id=candidate.model.model_id,
                    protocol_family="siliconflow-rerank",
                    call_kind="rerank",
                    role="rerank",
                    logical_call_id=logical_call_id,
                    input_only=True,
                    token_usage_supported=candidate.model.capabilities.token_usage,
                ) as usage_meter:
                    response = await client.post(
                        candidate.model.rerank_path,
                        json={
                            "model": candidate.model.model_id,
                            "query": query,
                            "documents": texts,
                            "top_n": top_n,
                        },
                    )
                    response.raise_for_status()
                    results = response.json()
                    # Keep real Usage even when the ranking is inadmissible.
                    # Validation belongs inside the attempt's failure boundary.
                    usage_meter.usage = results
                    if not isinstance(results, dict) or not isinstance(
                        results.get("results"), list
                    ):
                        raise ValueError("Malformed reranker response")
                    if strict and len(results["results"]) != top_n:
                        raise ValueError("Malformed reranker result count")
                    seen = set()
                    for result in results["results"]:
                        if (
                            not isinstance(result, dict)
                            or type(result.get("index")) is not int
                            or not 0 <= result["index"] < len(docs)
                            or result["index"] in seen
                            or type(result.get("relevance_score")) not in (float, int)
                            or not math.isfinite(result["relevance_score"])
                        ):
                            raise ValueError("Malformed reranker result")
                        seen.add(result["index"])
                    filtered_results = [
                        r
                        for r in results["results"]
                        if r["relevance_score"] >= score_threshold
                    ]
                    reranked_docs = [docs[r["index"]] for r in filtered_results[:top_k]]
                    logger.bind(
                        input_count=len(docs), result_count=len(reranked_docs)
                    ).debug("Rerank response validated")
                    return reranked_docs

        except httpx.HTTPError as e:
            if strict:
                raise
            logger.opt(exception=True).warning(
                "SiliconFlow Rerank API 请求失败: {}", sanitize_exception_text(e)
            )
            return docs[:top_k]
        except Exception as e:
            if is_billing_failure(e):
                raise
            if strict:
                raise
            logger.opt(exception=True).warning(
                "SiliconFlow 重排序失败: {}", sanitize_exception_text(e)
            )
            return docs[:top_k]

    async def close(self):
        """关闭客户端连接"""
        clients = [self.client, *self._retired_clients]
        for client in clients:
            if client and hasattr(client, "aclose"):
                await client.aclose()
        self._retired_clients.clear()
        logger.debug("重排序服务客户端已关闭")


# 全局单例
_embedding_service_instance: EmbeddingService | None = None
_reranker_service_instance: RerankerService | None = None

# 线程锁，确保单例初始化的线程安全
_embedding_service_lock = threading.Lock()
_reranker_service_lock = threading.Lock()


async def probe_retrieval_model(candidate: ResolvedModel, role: str) -> None:
    """Send one small measured request with the selected account and model."""
    if role == ROLE_EMBEDDING:
        service = EmbeddingService()
        try:
            await service._embed_via_openai_api(
                ["Sakura AI model connectivity check"],
                candidate=candidate,
                client=service._refresh_client(candidate),
            )
        finally:
            await service.close()
        return
    service = RerankerService()
    try:
        await service._rerank_request(
            "Sakura AI model connectivity check",
            [{"content": "Sakura AI"}],
            1,
            0,
            candidate=candidate,
            client=service._refresh_client(candidate),
            strict=True,
        )
    finally:
        await service.close()


def get_embedding_service() -> EmbeddingService:
    """获取嵌入服务单例（线程安全）"""
    global _embedding_service_instance
    if _embedding_service_instance is None:
        with _embedding_service_lock:
            # 双重检查锁定
            if _embedding_service_instance is None:
                _embedding_service_instance = EmbeddingService()
    return _embedding_service_instance


def get_reranker_service() -> RerankerService:
    """获取重排序服务单例（线程安全）"""
    global _reranker_service_instance
    if _reranker_service_instance is None:
        with _reranker_service_lock:
            # 双重检查锁定
            if _reranker_service_instance is None:
                _reranker_service_instance = RerankerService()
    return _reranker_service_instance


async def close_embedding_service():
    """关闭嵌入服务实例，释放资源"""
    global _embedding_service_instance
    if _embedding_service_instance is not None:
        await _embedding_service_instance.close()
        _embedding_service_instance = None


async def close_reranker_service():
    """关闭重排序服务实例，释放资源"""
    global _reranker_service_instance
    if _reranker_service_instance is not None:
        await _reranker_service_instance.close()
        _reranker_service_instance = None
