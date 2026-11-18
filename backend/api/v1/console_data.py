"""Native console data and actions for repository memory and vector storage."""

import asyncio
from typing import Literal
from urllib.parse import parse_qs, urlsplit

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import RedirectResponse
from loguru import logger
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.v1.deps import require_api_super_admin
from backend.api.v1.private_routes import PrivateAPIRoute
from backend.api.v1.repository_memory import router as memory_router
from backend.services.vector_store import get_vector_store
from backend.webui.deps import get_db, require_csrf_header, toast_redirect
from backend.webui.helpers.admin_log import log_admin_action

router = APIRouter(
    prefix="/console", tags=["Console Data"], route_class=PrivateAPIRoute
)
router.include_router(memory_router)


def action_result(response):
    if isinstance(response, RedirectResponse):
        location = response.headers.get("location", "")
        query = parse_qs(urlsplit(location).query)
        message = query.get("_toast", [""])[0]
        if query.get("_toast_type", [""])[0] == "error":
            raise HTTPException(400, message or "operation_failed")
        return {"success": True, "message": message}
    return response


@router.get("/memory/files")
@router.put("/memory/file", dependencies=[Depends(require_csrf_header)])
@router.delete("/memory/file", dependencies=[Depends(require_csrf_header)])
@router.post("/memory/{action}", dependencies=[Depends(require_csrf_header)])
async def retired_file_memory(user=Depends(require_api_super_admin)):
    raise HTTPException(410, "repository_file_memory_retired")


@router.get("/storage")
async def collections(user=Depends(require_api_super_admin)):
    def read():
        store = get_vector_store()
        return [
            {
                "name": item.name,
                "doc_count": item.count(),
                "metadata": item.metadata or {},
            }
            for item in store.client.list_collections()
        ]

    try:
        return {"items": await asyncio.to_thread(read)}
    except Exception:
        logger.exception("测试 ChromaDB 连接失败 / chromadb connection test failed")
        raise HTTPException(
            status_code=503, detail="ChromaDB 连接测试失败，请检查服务状态"
        ) from None


@router.get("/storage/{name}")
async def collection_detail(
    name: str,
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=100),
    user=Depends(require_api_super_admin),
):
    def read():
        collection = get_vector_store().client.get_collection(name=name)
        data = collection.get(
            limit=limit, offset=offset, include=["documents", "metadatas"]
        )
        documents, metadata = data.get("documents") or [], data.get("metadatas") or []
        return {
            "name": name,
            "total": collection.count(),
            "offset": offset,
            "limit": limit,
            "metadata": collection.metadata or {},
            "documents": [
                {
                    "id": value,
                    "content": documents[index] if index < len(documents) else "",
                    "metadata": metadata[index] if index < len(metadata) else {},
                }
                for index, value in enumerate(data.get("ids") or [])
            ],
        }

    return await asyncio.to_thread(read)


async def _collection_action(name: str, action: str, db, user):
    if action == "delete":
        try:
            store = get_vector_store()
            await asyncio.to_thread(store.client.delete_collection, name=name)
            logger.info("Collection {} 已删除, by={}", name, user["sub"])
            await log_admin_action(
                db, user["user_id"], "vector_db_delete_collection", "collection", name
            )
        except Exception as exc:
            logger.error("删除 Collection {} 失败: {}", name, exc)
            return toast_redirect(
                "/vector-db/", "vector_db.delete_failed", "error", lang="zh-CN"
            )
        return toast_redirect(
            "/vector-db/", "vector_db.collection_deleted", lang="zh-CN"
        )

    try:
        store = get_vector_store()
        old_metadata = {}
        try:
            old_collection = await asyncio.to_thread(
                store.client.get_collection, name=name
            )
            old_metadata = old_collection.metadata or {}
        except Exception:
            logger.warning("获取 Collection {} 元数据失败，将使用空元数据重建", name)

        await asyncio.to_thread(store.client.delete_collection, name=name)
        await asyncio.to_thread(
            store.client.create_collection, name=name, metadata=old_metadata
        )
        logger.info("Collection {} 已清空, by={}", name, user["sub"])
        await log_admin_action(
            db, user["user_id"], "vector_db_clear_collection", "collection", name
        )
    except Exception as exc:
        logger.error("清空 Collection {} 失败: {}", name, exc)
        return toast_redirect(
            f"/vector-db/collection/{name}",
            "vector_db.clear_failed",
            "error",
            lang="zh-CN",
        )
    return toast_redirect(
        f"/vector-db/collection/{name}",
        "vector_db.collection_cleared",
        lang="zh-CN",
    )


@router.post("/storage/{name}/{action}")
async def collection_action(
    name: str,
    action: Literal["clear", "delete"],
    request: Request,
    user=Depends(require_api_super_admin),
    db: AsyncSession = Depends(get_db),
    csrf=Depends(require_csrf_header),
):
    return action_result(await _collection_action(name, action, db, user))


class DocumentSelection(BaseModel):
    ids: list[str] = Field(min_length=1)


@router.post(
    "/storage/{name}/documents/delete", dependencies=[Depends(require_csrf_header)]
)
async def delete_documents(
    name: str,
    body: DocumentSelection,
    user=Depends(require_api_super_admin),
    db: AsyncSession = Depends(get_db),
):
    collection = await asyncio.to_thread(
        get_vector_store().client.get_collection, name=name
    )
    await asyncio.to_thread(collection.delete, ids=body.ids)
    await log_admin_action(
        db,
        user["user_id"],
        "vector_db_delete_docs",
        "documents",
        name,
        {"requested_count": len(body.ids)},
    )
    return {"success": True}
