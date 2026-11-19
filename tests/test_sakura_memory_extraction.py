from unittest.mock import Mock

import pytest
from fastapi import HTTPException

from backend.api.v1 import console_data as route_module
from backend.services.document_service import DocumentService
from backend.services.vector_store import VectorStore


@pytest.mark.asyncio
async def test_legacy_memory_mutations_are_retired():
    with pytest.raises(HTTPException) as error:
        await route_module.retired_file_memory(user={"user_id": 7})
    assert error.value.status_code == 410


@pytest.mark.asyncio
async def test_project_document_discovery_excludes_archived_memory(tmp_path):
    for name in (
        ".agents/docs/guidance.md",
        ".agents/rules/conventions.md",
        ".agents/skills/task/SKILL.md",
        ".sakura/docs/guidance.md",
        ".sakura/rules/conventions.md",
        ".sakura/plans/plan.md",
        ".sakura/memory/old.md",
        ".sakura/SAKURA.md",
    ):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"# {name}", encoding="utf-8")

    docs = await DocumentService().scan_project_documents(str(tmp_path))
    assert [doc["file_path"] for doc in docs] == [
        ".agents/docs/guidance.md",
        ".agents/rules/conventions.md",
    ]
    assert all(".sakura" not in doc["content"] for doc in docs)


@pytest.mark.asyncio
async def test_project_rag_never_reuses_legacy_index():
    current = Mock()
    current.count.return_value = 0
    legacy = Mock()
    legacy.count.return_value = 3
    store = VectorStore.__new__(VectorStore)
    store.client = Mock()
    store.client.get_or_create_collection.side_effect = lambda name, **_: (
        legacy if name == "owner_repo" else current
    )

    assert await store.get_collection_count("Owner/Repo") == 0
    assert await store.get_collection_count("owner/repo") == 0
    names = [
        call.kwargs["name"]
        for call in store.client.get_or_create_collection.call_args_list
    ]
    assert names[0] == names[1]
    assert names[0].startswith("project_docs_")
    legacy.count.assert_not_called()
