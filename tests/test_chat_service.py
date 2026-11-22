import asyncio
import base64
import json
import uuid
from datetime import timedelta
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
import pytest_asyncio
from fastapi import HTTPException
from PIL import Image
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.requests import ClientDisconnect, Request

from backend.api.v1.chat import (
    EditTurnApproval,
    SendTurn,
    edit_turn_approval,
    send_turn,
)
from backend.api.v1.chat import chat_options as available_chat_options
from backend.api.v1.chat import conversation as chat_detail
from backend.core.ai_protocol.models import (
    StopReason,
    UnifiedStreamEvent,
    UnifiedToolCall,
)
from backend.core.time_service import now_utc
from backend.models import database
from backend.models.agent_team_models import (
    AgentCloudPublication,
    AgentCloudSubmission,
    AgentTeamTask,
)
from backend.models.chat_models import (
    ChatAction,
    ChatConversation,
    ChatFollowup,
    ChatTurn,
    UserMemory,
    UserMemoryRevision,
)
from backend.models.database import AppConfig, RepositoryMemory
from backend.models.global_memory_models import (
    GlobalExperience,
    GlobalExperienceRevision,
)
from backend.models.service_execution_models import ServiceExecutionOwnership
from backend.models.telegram_models import TelegramUser
from backend.services import (
    chat_followups,
    chat_service,
    chat_tools,
    github_write_service,
)
from backend.services.approval_review import ActionReview
from backend.services.billing_context import get_billing_context
from backend.services.global_memory_service import (
    add_global_experience,
    revise_experience,
)

USER = {"user_id": 1, "sub": "owner"}
OTHER = {"user_id": 2, "sub": "other"}
_HEAD = "a" * 40
_NEW_HEAD = "b" * 40
_COMMIT_PLAN = {
    "branch": "feature/documentation",
    "head_sha": _HEAD,
    "message": "Update generated manifest documentation",
    "files": [
        {"path": "docs/readme.txt", "content": "Actual UTF-8 text\r\n"},
        {"path": "obsolete.txt", "content": None},
    ],
}


@pytest_asyncio.fixture
async def chat_db(monkeypatch, tmp_path):
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{(tmp_path / 'chat.db').as_posix()}"
    )
    async with engine.begin() as conn:
        for model in (
            TelegramUser,
            ChatConversation,
            ChatTurn,
            ChatFollowup,
            ChatAction,
            AgentTeamTask,
            AgentCloudSubmission,
            AgentCloudPublication,
            UserMemory,
            UserMemoryRevision,
            RepositoryMemory,
            GlobalExperience,
            GlobalExperienceRevision,
            AppConfig,
            ServiceExecutionOwnership,
        ):
            await conn.run_sync(model.__table__.create)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(database, "async_session", factory)
    model = SimpleNamespace(capabilities=SimpleNamespace(vision=True))
    monkeypatch.setattr(
        chat_service,
        "resolve_role_from_config",
        AsyncMock(
            return_value=SimpleNamespace(candidates=[SimpleNamespace(model=model)])
        ),
    )
    async with factory() as db:
        db.add_all(
            [
                TelegramUser(id=1, github_username="owner"),
                TelegramUser(id=2, github_username="other"),
            ]
        )
        await db.commit()
    yield factory
    await engine.dispose()


async def create(factory, *, repo=False):
    conversation = str(uuid.uuid4())
    async with factory() as db:
        db.add(
            ChatConversation(
                id=conversation,
                owner_id=1,
                title="Conversation",
                repository="owner/project" if repo else None,
                repository_id="23" if repo else None,
            )
        )
        await db.commit()
    return conversation


@pytest.mark.asyncio
async def test_chat_retrieves_only_its_owners_confirmed_cloud_publications(
    chat_db, monkeypatch
):
    conversation = await create(chat_db, repo=True)
    repo = SimpleNamespace(id=23, full_name="owner/project")
    authorize = AsyncMock(return_value=repo)
    monkeypatch.setattr(chat_tools, "open_repository", authorize)

    async with chat_db() as db:
        for identifier, task_values, proof_values, owner in (
            (71, {}, {}, 1),
            (72, {"status": "waiting_ci"}, {"candidate_pr_number": 12}, 1),
            (73, {"status": "pushing"}, {}, 1),
            (74, {"status": "failed", "failed_phase": "publication_unknown"}, {}, 1),
            (75, {}, {"generation": 0}, 1),
            (76, {}, {"operation_id": "old-operation"}, 1),
            (77, {}, {"commit_sha": _HEAD}, 1),
            (78, {}, {"candidate_pr_number": 13}, 1),
            (79, {}, {}, 2),
            (80, {"repo_full_name": "owner/other"}, {}, 1),
            (81, {"source_type": "manual"}, {}, 1),
            (82, {"pr_url": "https://invalid.example/other"}, {}, 1),
        ):
            operation = f"task-operation-{identifier}"
            task = {
                "id": identifier,
                "source_type": "cloud",
                "repo_full_name": "OWNER/Project",
                "repo_owner": "owner",
                "repo_name": "project",
                "title": "Unserialized task title",
                "started_by": "OWNER",
                "status": "completed",
                "current_phase": "completed",
                "pr_number": 12,
                "pr_url": "https://github.com/owner/project/pull/12",
                "base_commit_sha": _HEAD,
                "pr_head_sha": _NEW_HEAD,
                "resume_count": 1,
                "billing_operation_id": operation,
            }
            proof = {
                "task_id": identifier,
                "generation": 1,
                "operation_id": operation,
                "commit_sha": _NEW_HEAD,
                "pr_body": "Unserialized publication body",
            }
            db.add_all(
                [
                    AgentTeamTask(**{**task, **task_values}),
                    AgentCloudSubmission(
                        request_key=f"{identifier:064d}",
                        intent_digest="c" * 64,
                        task_id=identifier,
                        actor_user_id=owner,
                        reference_context="Unserialized task context",
                    ),
                    AgentCloudPublication(**{**proof, **proof_values}),
                ]
            )
        await db.commit()

    results = {}

    async def runtime(*, messages, tools, invoke_tool, **_rest):
        assert "cloud_task_evidence" in {item["function"]["name"] for item in tools}

        async def read(identifier, name="cloud_task_evidence"):
            response = await invoke_tool(
                {
                    "id": f"{name}-{identifier}",
                    "function": {
                        "name": name,
                        "arguments": json.dumps({"number": identifier}),
                    },
                }
            )
            return json.loads(response.message["content"])

        for identifier in range(71, 84):
            results[identifier] = await read(identifier)
        results["status"] = await read(71, "cloud_task")
        results["other_status"] = await read(79, "cloud_task")
        # A replacement repository identity invalidates even an owned task.
        authorize.return_value = SimpleNamespace(id=24, full_name="owner/project")
        results["changed_repository"] = await read(71)
        authorize.return_value = repo
        async with chat_db() as db:
            actor = await db.get(TelegramUser, 1)
            actor.is_active = False
            await db.commit()
        results["inactive_actor"] = await read(71)
        return SimpleNamespace(
            messages=[*messages, {"role": "assistant", "content": "Processed"}],
            finish_reason="stop",
        )

    monkeypatch.setattr(
        chat_service,
        "get_platform_runtime",
        lambda: SimpleNamespace(available=lambda: True, run=runtime),
    )
    turn = await admit(chat_db, conversation, "Find my cloud task deliverables")
    events = [event async for event in chat_service.stream_turn(turn)]
    assert events[-1]["status"] == "completed"
    artifact = {
        "kind": "pull_request",
        "publication": "created_as_draft",
        "pr_number": 12,
        "pr_url": "https://github.com/owner/project/pull/12",
        "published_commit_sha": _NEW_HEAD,
        "commit_url": f"https://github.com/owner/project/commit/{_NEW_HEAD}",
    }
    assert results[71] == {"id": 71, "artifacts": [artifact]}
    assert results[72] == {
        "id": 72,
        "artifacts": [{**artifact, "publication": "updated"}],
    }
    for identifier in (73, 74, 75, 76, 77, 78, 82):
        assert results[identifier] == {"id": identifier, "artifacts": []}
    for identifier in (
        79,
        80,
        81,
        83,
        "other_status",
        "changed_repository",
        "inactive_actor",
    ):
        assert results[identifier] == {"error": "tool_unavailable_or_denied"}
    assert results["status"] == {
        "id": 71,
        "status": "completed",
        "phase": "completed",
        "pr_url": artifact["pr_url"],
    }
    assert "Unserialized" not in json.dumps(results)
    assert all(
        not call.kwargs.get("write", False) for call in authorize.await_args_list
    )


async def _save_chat_tool_history(
    factory, *, events, owner=1, archived=False, deleted=False
):
    current = now_utc()
    conversation_id, turn_id = str(uuid.uuid4()), str(uuid.uuid4())
    async with factory() as db:
        db.add(
            ChatConversation(
                id=conversation_id,
                owner_id=owner,
                title="Example conversation",
                archived_at=current if archived else None,
                deleted_at=current if deleted else None,
            )
        )
        db.add(
            ChatTurn(
                id=turn_id,
                conversation_id=conversation_id,
                request_id=turn_id,
                request_digest="a" * 64,
                message="Check the saved conversation.",
                answer="The operation returned a result.",
                status="completed",
                tool_events=events,
            )
        )
        await db.commit()
    return conversation_id, turn_id


@pytest.mark.asyncio
async def test_tool_history_search_keeps_owner_and_archive_scopes(chat_db):
    visible = [{"name": "github_ci_diagnostics", "status": "completed"}]
    own, _ = await _save_chat_tool_history(chat_db, events=visible)
    archived, _ = await _save_chat_tool_history(chat_db, archived=True, events=visible)
    await _save_chat_tool_history(chat_db, owner=2, events=visible)
    await _save_chat_tool_history(chat_db, deleted=True, events=visible)
    await _save_chat_tool_history(
        chat_db, events=[{"name": "github_branches", "status": "failed"}]
    )
    async with chat_db() as db:
        for query in ("GitHub CI diagnostics", "github_ci_diagnostics", "已完成"):
            active = await chat_service.list_conversations(db, 1, query, False, 0)
            past = await chat_service.list_conversations(db, 1, query, True, 0)
            assert [row.id for row in active] == [own]
            assert [row.id for row in past] == [archived]
        assert (
            await chat_service.list_conversations(db, 1, "github%diagnostics", False, 0)
            == []
        )


@pytest.mark.asyncio
async def test_turn_history_returns_saved_evidence_without_searching_other_json_fields(
    chat_db,
):
    conversation, turn = await _save_chat_tool_history(
        chat_db,
        events=[
            {
                "name": "propose_commit",
                "status": "approval_required",
                "result": "unindexed-marker",
            },
            "invalid-event",
            {"name": {"other": "unindexed-nested-marker"}, "status": "failed"},
        ],
    )
    await _save_chat_tool_history(
        chat_db, events={"name": "unindexed-object-marker", "status": "completed"}
    )
    async with chat_db() as db:
        for query in ("propose commit", "Awaiting approval", "待确认"):
            detail = await chat_detail(
                uuid.UUID(conversation), offset=0, q=query, db=db, user=USER
            )
            assert [item["id"] for item in detail["turns"]] == [turn]
        for query in (
            "unindexed-marker",
            "unindexed-nested-marker",
            "unindexed-object-marker",
        ):
            assert await chat_service.list_conversations(db, 1, query, False, 0) == []
            detail = await chat_detail(
                uuid.UUID(conversation), offset=0, q=query, db=db, user=USER
            )
            assert detail["turns"] == []
        detail = await chat_detail(
            uuid.UUID(conversation), offset=0, q="failed", db=db, user=USER
        )
        assert detail["turns"] == []
        with pytest.raises(HTTPException) as refused:
            await chat_detail(
                uuid.UUID(conversation), offset=0, q="propose commit", db=db, user=OTHER
            )
        assert refused.value.status_code == 404


async def admit(factory, conversation, message="Hello", *, request_id=None, user=USER):
    async with factory() as db:
        return await chat_service.admit_turn(
            db,
            conversation_id=conversation,
            user=user,
            request_id=request_id or str(uuid.uuid4()),
            message=message,
        )


@pytest.mark.asyncio
async def test_chat_steers_at_the_pi_boundary_and_claims_queued_messages_in_order(
    chat_db, monkeypatch
):
    if not chat_service.get_platform_runtime().available():
        pytest.skip("Pinned Pi runtime is unavailable in this source checkout")
    dialog = await create(chat_db)
    first = await admit(chat_db, dialog, message="Start here")
    provider_waiting = asyncio.Event()
    allow_completion = asyncio.Event()
    requests = []

    async def stream(_self, messages, **_kwargs):
        requests.append(messages)
        index = len(requests)

        async def chunks():
            if index == 1:
                yield UnifiedStreamEvent(type="text_delta", text="Initial response")
                provider_waiting.set()
                await allow_completion.wait()
            else:
                yield UnifiedStreamEvent(type="text_delta", text="Guided response")
            yield UnifiedStreamEvent(type="done", stop_reason=StopReason.END_TURN)

        return chunks()

    async def add(message, delivery, request=None):
        async with chat_db() as db:
            return await chat_followups.enqueue(
                db,
                conversation_id=dialog,
                owner_id=USER["user_id"],
                request_id=request or str(uuid.uuid4()),
                message=message,
                delivery=delivery,
            )

    async def consume():
        return [event async for event in chat_service.stream_turn(first)]

    monkeypatch.setattr(chat_service.AIApiClient, "stream_with_retry", stream)
    consumer = asyncio.create_task(consume())
    try:
        await asyncio.wait_for(provider_waiting.wait(), timeout=10)
        guide = await add("Use a different approach", "steer")
        one = await add("Queued first", "queue")
        two = await add("Queued second", "queue")
        assert (await add(guide.message, "steer", guide.request_id)).id == guide.id
        async with chat_db() as db:
            with pytest.raises(chat_service.ChatError, match="chat_turn_in_progress"):
                await chat_followups.start_queued(db, dialog, one.id, USER)
    finally:
        allow_completion.set()
        frames = await asyncio.wait_for(consumer, timeout=15)
    assert frames[-1]["status"] == "completed"
    assert [
        (frame["id"], frame["message"])
        for frame in frames
        if frame["type"] == "steering"
    ] == [(guide.id, guide.message)]
    assert requests[1][-1] == {"role": "user", "content": guide.message}
    async with chat_db() as db:
        detail = await chat_detail(
            uuid.UUID(dialog), offset=0, q="different approach", db=db, user=USER
        )
        assert detail["turns"][0]["guidance"] == [guide.message]
        with pytest.raises(chat_service.ChatError, match="chat_followup_queue_order"):
            await chat_followups.start_queued(db, dialog, two.id, USER)
    async with chat_db() as db:
        with pytest.raises(chat_service.ChatError, match="chat_conversation_missing"):
            await chat_followups.start_queued(db, dialog, one.id, OTHER)
    async with chat_db() as db:
        first_queued = await chat_followups.start_queued(db, dialog, one.id, USER)
        assert first_queued.messages[-1] == {"role": "user", "content": one.message}
    async with chat_db() as db:
        assert (await chat_followups.start_queued(db, dialog, one.id, USER)).replayed
        assert [
            item["id"]
            for item in await chat_followups.list_pending(db, dialog, USER["user_id"])
        ] == [two.id]


@pytest.mark.asyncio
async def test_pending_guide_is_recoverable_after_turn_end_and_can_be_removed(chat_db):
    dialog = await create(chat_db)
    active = await admit(chat_db, dialog)
    request = str(uuid.uuid4())
    async with chat_db() as db:
        guide = await chat_followups.enqueue(
            db,
            conversation_id=dialog,
            owner_id=USER["user_id"],
            request_id=request,
            message="Late instruction",
            delivery="steer",
        )
    assert await chat_service._finish_turn(active, "completed", "Done", None)
    async with chat_db() as db:
        items = await chat_followups.list_pending(db, dialog, USER["user_id"])
        assert [(item["id"], item["delivery"]) for item in items] == [
            (guide.id, "queue")
        ]
        await chat_followups.cancel_pending(db, dialog, guide.id, USER["user_id"])
    async with chat_db() as db:
        assert await chat_followups.list_pending(db, dialog, USER["user_id"]) == []
        with pytest.raises(chat_service.ChatError, match="chat_followup_cancelled"):
            await chat_followups.start_queued(db, dialog, guide.id, USER)


@pytest.mark.asyncio
async def test_chat_model_selection_pins_the_configured_account_and_effort(
    chat_db, monkeypatch
):
    first, selected = [
        SimpleNamespace(
            account_id=account_id,
            provider=SimpleNamespace(id="provider", label="Provider"),
            model=SimpleNamespace(
                model_id="same-model",
                display_name="Shared model",
                capabilities=SimpleNamespace(vision=False, effort=effort),
            ),
            effective_protocol=SimpleNamespace(value="openai_compatible"),
            credential="credential-fixture",
        )
        for account_id, effort in [("first", False), ("second", True)]
    ]
    role = AsyncMock(return_value=SimpleNamespace(candidates=[first, selected]))
    monkeypatch.setattr(chat_service, "resolve_role_from_config", role)
    monkeypatch.setattr("backend.api.v1.chat.resolve_role_from_config", role)
    monkeypatch.setattr(
        "backend.api.v1.chat.get_platform_runtime",
        lambda: SimpleNamespace(available=lambda: True),
    )
    options = await available_chat_options(USER)
    assert len({item.id for item in options.models}) == 2
    assert options.models[0].efforts == ()
    assert options.models[1].efforts == ("low", "medium", "high")
    assert "credential-fixture" not in options.model_dump_json()
    assert [mode.id for mode in options.approval_modes if mode.available] == [
        "ask",
        "auto",
        "bypass",
    ]
    conversation = await create(chat_db)
    request_id = str(uuid.uuid4())
    async with chat_db() as db:
        for overrides, error_code in (
            ({"model_option_id": "d" * 64}, "chat_model_option_unavailable"),
            ({"reasoning_effort": "high"}, "chat_reasoning_effort_unavailable"),
            ({"approval_mode": "invalid"}, "chat_approval_mode_unavailable"),
        ):
            with pytest.raises(chat_service.ChatError) as refused:
                await chat_service.admit_turn(
                    db,
                    conversation_id=conversation,
                    user=USER,
                    request_id=request_id,
                    message="Fixture",
                    **overrides,
                )
            assert refused.value.code == error_code
        admitted = await chat_service.admit_turn(
            db,
            conversation_id=conversation,
            user=USER,
            request_id=request_id,
            message="Fixture",
            model_option_id=options.models[1].id,
            reasoning_effort="high",
        )
        assert (
            admitted.model_candidate is selected and admitted.reasoning_effort == "high"
        )
        assert "credential-fixture" not in repr(admitted)
        with pytest.raises(chat_service.ChatError, match="chat_request_conflict"):
            await chat_service.admit_turn(
                db,
                conversation_id=conversation,
                user=USER,
                request_id=request_id,
                message="Fixture",
                model_option_id=options.models[1].id,
                reasoning_effort="low",
            )


@pytest.mark.asyncio
async def test_native_chat_streams_and_recovers_history(chat_db, monkeypatch):
    if not chat_service.get_platform_runtime().available():
        pytest.skip("Pinned Pi runtime is unavailable in this source checkout")
    conversation = await create(chat_db)

    async def stream(_self, messages, **kwargs):
        assert get_billing_context().user_id == 1
        assert kwargs["role"] == "main"
        assert messages[-1]["role"] == "user"

        async def chunks():
            yield UnifiedStreamEvent(type="text_delta", text="Hello ")
            yield UnifiedStreamEvent(type="text_delta", text="world")
            yield UnifiedStreamEvent(type="done", stop_reason=StopReason.END_TURN)

        return chunks()

    monkeypatch.setattr(chat_service.AIApiClient, "stream_with_retry", stream)
    request_id = str(uuid.uuid4())
    first = await admit(chat_db, conversation, request_id=request_id)
    events = [item async for item in chat_service.stream_turn(first)]
    assert [(event["type"], event.get("text")) for event in events] == [
        ("admitted", None),
        ("text", "Hello "),
        ("text", "world"),
        ("done", None),
    ]
    assert events[-1]["status"] == "completed"
    replay = await admit(chat_db, conversation, request_id=request_id)
    assert replay.id == first.id and replay.replayed
    with pytest.raises(chat_service.ChatError, match="chat_request_conflict"):
        await admit(chat_db, conversation, "Different", request_id=request_id)
    with pytest.raises(chat_service.ChatError, match="chat_conversation_missing"):
        await admit(chat_db, conversation, user=OTHER)
    second = await admit(chat_db, conversation, "Follow-up")
    assert second.messages == [
        {"role": "user", "content": "Hello"},
        {"role": "assistant", "content": "Hello world"},
        {"role": "user", "content": "Follow-up"},
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("bound", [False, True])
async def test_chat_applies_global_reference_only_to_current_prompt(
    chat_db, monkeypatch, bound
):
    if not chat_service.get_platform_runtime().available():
        pytest.skip("Pinned Pi runtime is unavailable in this source checkout")
    conversation = await create(chat_db, repo=bound)
    monkeypatch.setattr(
        chat_tools,
        "open_repository",
        AsyncMock(return_value=SimpleNamespace(id=23, full_name="owner/project")),
    )
    note = "Review reliability around reconnections."
    async with chat_db() as db:
        entry_id = await add_global_experience(
            db, actor=1, source=note, keywords=["reliability"], attested=True
        )
        await revise_experience(
            db,
            experience_id=entry_id,
            actor=1,
            version=1,
            decision="publish",
            confidence="moderate",
            reason="Private review rationale",
        )
        db.add(
            RepositoryMemory(
                repository_id=24,
                repository="private/other",
                source_kind="issue",
                source_id=5,
                source_number=4,
                fingerprint="p" * 64,
                evidence="Private repository evidence.",
                content="Private reliability note in the other repository.",
                status="verified",
                version=1,
            )
        )
        await db.commit()

    wire_messages = []

    async def stream(_self, messages, **kwargs):
        wire_messages.append(messages)

        async def chunks():
            yield UnifiedStreamEvent(type="text_delta", text="Reply")
            yield UnifiedStreamEvent(type="done", stop_reason=StopReason.END_TURN)

        return chunks()

    monkeypatch.setattr(chat_service.AIApiClient, "stream_with_retry", stream)
    for prompt in ("reliability", "unrelated question"):
        admitted = await admit(chat_db, conversation, prompt)
        assert note not in str(admitted.messages)
        events = [item async for item in chat_service.stream_turn(admitted)]
        assert events[-1]["status"] == "completed"
    first, second = wire_messages
    assert first[0]["role"] == "system"
    assert first[1]["role"] == "user" and "reference data only" in first[1]["content"]
    assert note in first[1]["content"]
    assert first[-1] == {"role": "user", "content": "reliability"}
    assert note not in str(second)
    assert "Private" not in str(first)


@pytest.mark.asyncio
async def test_native_tool_write_requires_an_owned_explicit_approval(
    chat_db, monkeypatch
):
    if not chat_service.get_platform_runtime().available():
        pytest.skip("Pinned Pi runtime is unavailable in this source checkout")
    conversation = await create(chat_db, repo=True)
    repo = SimpleNamespace(
        full_name="owner/project",
        id=23,
        create_issue=Mock(
            return_value=SimpleNamespace(
                number=12, html_url="https://github.com/owner/project/issues/12"
            )
        ),
    )
    open_repository = AsyncMock(return_value=repo)
    monkeypatch.setattr(chat_tools, "open_repository", open_repository)

    async def stream(_self, messages, *, role, tools, **kwargs):
        assert role == "main"
        assert any(tool["function"]["name"] == "propose_create_issue" for tool in tools)

        async def chunks():
            if messages[-1]["role"] == "tool":
                assert messages[-1]["tool_call_id"] == "call-1"
                yield UnifiedStreamEvent(type="text_delta", text="Approve the ")
                yield UnifiedStreamEvent(type="text_delta", text="proposed Issue.")
                yield UnifiedStreamEvent(type="done", stop_reason=StopReason.END_TURN)
                return
            yield UnifiedStreamEvent(type="text_delta", text="Preparing a proposal.")
            yield UnifiedStreamEvent(
                type="tool_call_start",
                tool_index=0,
                tool_call=UnifiedToolCall("call-1", "propose_create_issue", ""),
            )
            yield UnifiedStreamEvent(
                type="tool_call_delta",
                tool_index=0,
                tool_call=UnifiedToolCall("", "", '{"title":"Test issue",'),
            )
            yield UnifiedStreamEvent(
                type="tool_call_delta",
                tool_index=0,
                tool_call=UnifiedToolCall("", "", '"body":"Test body"}'),
            )
            yield UnifiedStreamEvent(type="done", stop_reason=StopReason.TOOL_USE)

        return chunks()

    monkeypatch.setattr(
        chat_service.AIApiClient,
        "stream_with_retry",
        stream,
    )
    turn = await admit(chat_db, conversation, "Create an issue")
    events = [event async for event in chat_service.stream_turn(turn)]
    assert events[-1]["status"] == "completed"
    assert [event["type"] for event in events] == [
        "admitted",
        "text",
        "tool",
        "text",
        "text",
        "done",
    ]
    assert [event for event in events if event["type"] == "text"] == [
        {"type": "text", "text": "Preparing a proposal."},
        {"type": "text", "text": "Approve the ", "replace": True},
        {"type": "text", "text": "proposed Issue."},
    ]
    approval = next(event for event in events if event["type"] == "tool")
    assert approval["status"] == "approval_required"
    repo.create_issue.assert_not_called()

    async with chat_db() as db:
        with pytest.raises(chat_service.ChatError, match="chat_conversation_missing"):
            await chat_service.decide_action(
                db,
                conversation_id=conversation,
                action_id=approval["action_id"],
                user=OTHER,
                approve=True,
            )
    async with chat_db() as db:
        result = await chat_service.decide_action(
            db,
            conversation_id=conversation,
            action_id=approval["action_id"],
            user=USER,
            approve=True,
        )
        replay = await chat_service.decide_action(
            db,
            conversation_id=conversation,
            action_id=approval["action_id"],
            user=USER,
            approve=True,
        )
        assert (
            result
            == replay
            == {
                "status": "completed",
                "result": {
                    "number": 12,
                    "url": "https://github.com/owner/project/issues/12",
                },
            }
        )
    repo.create_issue.assert_called_once_with(title="Test issue", body="Test body")
    open_repository.assert_awaited_with("owner/project", "owner", write=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "name", "arguments", "verdict", "expected", "revoke"),
    [
        (
            "auto",
            "propose_create_branch",
            {"branch": "docs/update", "sha": _HEAD},
            "allow",
            "completed",
            False,
        ),
        (
            "auto",
            "propose_create_branch",
            {"branch": "docs/update", "sha": _HEAD},
            None,
            "failed",
            True,
        ),
        (
            "auto",
            "propose_create_issue",
            {"title": "Issue", "body": "Details"},
            "allow",
            "completed",
            False,
        ),
        (
            "auto",
            "propose_create_issue",
            {"title": "Issue", "body": "Details"},
            "allow\nshared_impact",
            "failed",
            False,
        ),
        (
            "auto",
            "propose_create_pull_request",
            {
                "base": "main",
                "head": "feature/topic",
                "head_sha": _HEAD,
                "title": "Update docs",
                "body": "Summary",
                "draft": False,
            },
            "shared_impact",
            "approval_required",
            False,
        ),
        (
            "auto",
            "propose_create_pull_request",
            {
                "base": "main",
                "head": "feature/topic",
                "head_sha": _HEAD,
                "title": "Update docs",
                "body": "Summary",
                "draft": True,
            },
            "sensitive_data",
            "approval_required",
            False,
        ),
        (
            "ask",
            "propose_create_issue",
            {"title": "Issue", "body": "Details"},
            None,
            "approval_required",
            False,
        ),
        (
            "bypass",
            "propose_create_issue",
            {"title": "Issue", "body": "Details"},
            None,
            "completed",
            False,
        ),
        (
            "bypass",
            "propose_create_issue",
            {"title": "Issue", "body": "Details"},
            None,
            "failed",
            True,
        ),
    ],
)
async def test_native_pi_approval_modes_use_the_same_owned_action_receipt(
    chat_db, monkeypatch, mode, name, arguments, verdict, expected, revoke
):
    if not chat_service.get_platform_runtime().available():
        pytest.skip("Pinned Pi runtime is unavailable in this source checkout")
    conversation = await create(chat_db, repo=True)
    repo = SimpleNamespace(full_name="owner/project", id=23)

    async def open_repository(repository, username, *, write=False):
        assert repository == "owner/project" and username == "owner"
        if revoke and write:
            async with chat_db() as db:
                user = await db.get(TelegramUser, 1)
                user.is_active = False
                await db.commit()
        return repo

    performer = Mock(return_value={"saved": True})
    monkeypatch.setattr(chat_tools, "open_repository", open_repository)
    monkeypatch.setattr(chat_tools, "perform_github_write", performer)
    decisions = AsyncMock(wraps=chat_service.decide_action)
    monkeypatch.setattr(chat_service, "decide_action", decisions)
    reviews = []

    async def stream(_self, messages, **kwargs):
        async def chunks():
            if "logical_call_factory" in kwargs:
                assert verdict is not None and kwargs.get("tools") is None
                assert kwargs["compress_input"] is False
                reviews.append(kwargs["logical_call_factory"]())
                evidence = json.loads(messages[-1]["content"])
                assert evidence == {
                    "repository": repo.full_name,
                    "action": name,
                    "arguments": arguments,
                    "user_requests": ["Apply a scoped operation"],
                }
                yield UnifiedStreamEvent(type="text_delta", text=verdict)
                yield UnifiedStreamEvent(type="done", stop_reason=StopReason.END_TURN)
            elif messages[-1]["role"] == "tool":
                result = json.loads(messages[-1]["content"])
                assert result.get("status", "failed") == expected
                yield UnifiedStreamEvent(
                    type="text_delta", text="Tool receipt recorded."
                )
                yield UnifiedStreamEvent(type="done", stop_reason=StopReason.END_TURN)
            else:
                yield UnifiedStreamEvent(
                    type="tool_call_start",
                    tool_index=0,
                    tool_call=UnifiedToolCall("call-owned", name, ""),
                )
                yield UnifiedStreamEvent(
                    type="tool_call_delta",
                    tool_index=0,
                    tool_call=UnifiedToolCall("", "", json.dumps(arguments)),
                )
                yield UnifiedStreamEvent(type="done", stop_reason=StopReason.TOOL_USE)

        return chunks()

    monkeypatch.setattr(chat_service.AIApiClient, "stream_with_retry", stream)
    request_id = str(uuid.uuid4())
    async with chat_db() as db:
        turn = await chat_service.admit_turn(
            db,
            conversation_id=conversation,
            user=USER,
            request_id=request_id,
            message="Apply a scoped operation",
            approval_mode=mode,
        )
    events = [event async for event in chat_service.stream_turn(turn)]
    assert events[-1]["status"] == "completed"
    tool = next(event for event in events if event["type"] == "tool")
    assert tool["status"] == expected
    decisions.assert_not_awaited()
    assert reviews == ([tool["action_id"]] if verdict is not None else [])
    async with chat_db() as db:
        action = await db.scalar(
            select(ChatAction).where(ChatAction.turn_id == turn.id)
        )
        row = await db.get(ChatTurn, turn.id)
        assert row.approval_mode == mode
        if expected == "completed":
            assert action.id == tool["action_id"]
            assert action.status == "completed" and action.approval_source == mode
            performer.assert_called_once_with(repo, name, arguments)
        else:
            if expected == "approval_required":
                assert action.id == tool["action_id"]
                assert action.status == "pending" and action.approval_source is None
                assert action.result == (
                    {"approval_reason": verdict} if verdict else None
                )
            elif verdict is not None:
                assert action.id == tool["action_id"] and action.status == "failed"
                assert action.result == {"error": "chat_action_review_unavailable"}
            else:
                assert action is None and "action_id" not in tool
            performer.assert_not_called()
        with pytest.raises(chat_service.ChatError, match="chat_request_conflict"):
            await chat_service.admit_turn(
                db,
                conversation_id=conversation,
                user=USER,
                request_id=request_id,
                message="Apply a scoped operation",
                approval_mode="auto" if mode == "ask" else "ask",
            )
    if expected == "approval_required" and verdict:
        async with chat_db() as db:
            with pytest.raises(chat_service.ChatError):
                await chat_service.decide_action(
                    db,
                    conversation_id=conversation,
                    action_id=tool["action_id"],
                    user=OTHER,
                    approve=True,
                )
            for _ in range(2):
                receipt = await chat_service.decide_action(
                    db,
                    conversation_id=conversation,
                    action_id=tool["action_id"],
                    user=USER,
                    approve=True,
                )
                assert receipt["status"] == "completed"
        performer.assert_called_once_with(repo, name, arguments)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change", [None, "same_mode", "mode", "mode_round_trip", "repository"]
)
async def test_pi_ai_review_reuses_intent_and_rechecks_live_authority(
    chat_db, monkeypatch, change
):
    conversation = await create(chat_db, repo=True)
    repo = SimpleNamespace(full_name="owner/project", id=23)
    fresh_repo = (
        SimpleNamespace(full_name=repo.full_name, id=24)
        if change == "repository"
        else repo
    )
    monkeypatch.setattr(
        chat_tools, "open_repository", AsyncMock(return_value=fresh_repo)
    )
    performer = Mock(return_value={"number": 42})
    monkeypatch.setattr(chat_tools, "perform_github_write", performer)
    entered, release = asyncio.Event(), asyncio.Event()

    async def held_review(_action):
        entered.set()
        await release.wait()
        return ActionReview.ALLOW

    review = AsyncMock(side_effect=held_review)
    async with chat_db() as db:
        turn = await chat_service.admit_turn(
            db,
            conversation_id=conversation,
            user=USER,
            request_id=str(uuid.uuid4()),
            message="Create an issue with the documented test details",
            approval_mode="auto",
        )
    billing = chat_service.BillingContext(
        USER["user_id"], turn.id, "chat", {"chat_turn_id": turn.id}
    )
    name, arguments = "propose_create_issue", {"title": "Fixture", "body": "Details"}
    with chat_service.bind_billing_context(billing):
        async with chat_service.service_execution_scope("chat", admit_billing=False):
            first = asyncio.create_task(
                chat_service._admit_tool_action(
                    turn, repo, "one", name, arguments, review
                )
            )
            try:
                await asyncio.wait_for(entered.wait(), 5)
                duplicate = await chat_service._admit_tool_action(
                    turn, repo, "two", name, arguments, review
                )
                assert duplicate["status"] == "reviewing" and performer.call_count == 0
                async with chat_db() as db:
                    if change in {"mode", "mode_round_trip"}:
                        await chat_service.set_pi_turn_approval(
                            db, conversation, turn.id, USER["user_id"], "ask"
                        )
                    if change in {"same_mode", "mode_round_trip"}:
                        await chat_service.set_pi_turn_approval(
                            db, conversation, turn.id, USER["user_id"], "auto"
                        )
            finally:
                release.set()
                settled = await first
    assert settled["action_id"] == duplicate["action_id"]
    review.assert_awaited_once()
    if change in {None, "same_mode"}:
        assert settled["status"] == "completed"
        performer.assert_called_once_with(repo, name, arguments)
    else:
        assert settled["status"] == "failed"
        assert settled["result"]["error"] == (
            "chat_action_review_interrupted"
            if change in {"mode", "mode_round_trip"}
            else "chat_repository_changed"
        )
        performer.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "verdict", [ActionReview.ALLOW, ActionReview.SECURITY_BOUNDARY]
)
async def test_pi_auto_reviews_a_fresh_tool_call_instead_of_reusing_an_ask_prompt(
    chat_db, monkeypatch, verdict
):
    conversation = await create(chat_db, repo=True)
    repo = SimpleNamespace(full_name="owner/project", id=23)
    monkeypatch.setattr(chat_tools, "open_repository", AsyncMock(return_value=repo))
    perform = Mock(return_value={"number": 42})
    monkeypatch.setattr(chat_tools, "perform_github_write", perform)
    review = AsyncMock(return_value=verdict)
    async with chat_db() as db:
        turn = await chat_service.admit_turn(
            db,
            conversation_id=conversation,
            user=USER,
            request_id=str(uuid.uuid4()),
            message="Open the requested issue.",
            approval_mode="ask",
        )
    billing = chat_service.BillingContext(
        USER["user_id"], turn.id, "chat", {"chat_turn_id": turn.id}
    )
    name = "propose_create_issue"
    args = {"title": "Fixture", "body": "Details"}
    with chat_service.bind_billing_context(billing):
        async with chat_service.service_execution_scope("chat", admit_billing=False):
            ask = await chat_service._admit_tool_action(
                turn, repo, "one", name, args, review
            )
            assert ask["status"] == "approval_required"
            async with chat_db() as db:
                await chat_service.set_pi_turn_approval(
                    db, conversation, turn.id, USER["user_id"], "auto"
                )
            assert (
                await chat_service._admit_tool_action(
                    turn, repo, "one", name, args, review
                )
                == ask
            )
            result = await chat_service._admit_tool_action(
                turn, repo, "two", name, args, review
            )
            assert result["action_id"] == ask["action_id"]
            again = await chat_service._admit_tool_action(
                turn, repo, "three", name, args, review
            )
            assert again == result
    review.assert_awaited_once()
    if verdict == ActionReview.ALLOW:
        assert result["status"] == "completed"
        perform.assert_called_once_with(repo, name, args)
    else:
        assert result["status"] == "approval_required"
        perform.assert_not_called()
        async with chat_db() as db:
            action = await db.get(ChatAction, ask["action_id"])
            assert action.result == {"approval_reason": verdict.value}


@pytest.mark.asyncio
@pytest.mark.parametrize("initial_mode", ["ask", "auto"])
async def test_pi_switches_approval_during_one_turn_without_releasing_old_proposals(
    chat_db, monkeypatch, initial_mode
):
    if not chat_service.get_platform_runtime().available():
        pytest.skip("Pinned Pi runtime is unavailable in this source checkout")
    dialogue = await create(chat_db, repo=True)
    repo = SimpleNamespace(full_name="owner/project", id=23)
    monkeypatch.setattr(chat_tools, "open_repository", AsyncMock(return_value=repo))
    performer = Mock(return_value={"number": 2})
    monkeypatch.setattr(chat_tools, "perform_github_write", performer)
    decisions = AsyncMock(side_effect=AssertionError("Unexpected approval decision"))
    monkeypatch.setattr(chat_service, "decide_action", decisions)
    resume = [asyncio.Event(), asyncio.Event()]
    reviews = []
    request_id = str(uuid.uuid4())

    async def stream(_self, messages, **kwargs):
        async def chunks():
            if "logical_call_factory" in kwargs:
                reviews.append(kwargs["logical_call_factory"]())
                yield UnifiedStreamEvent(
                    type="text_delta", text="explicit_authorization"
                )
                yield UnifiedStreamEvent(type="done", stop_reason=StopReason.END_TURN)
                return
            counter = sum(item["role"] == "tool" for item in messages)
            if counter < 3:
                if counter:
                    await resume[counter - 1].wait()
                yield UnifiedStreamEvent(
                    type="tool_call_start",
                    tool_index=0,
                    tool_call=UnifiedToolCall(
                        f"issue-{counter}", "propose_create_issue", ""
                    ),
                )
                yield UnifiedStreamEvent(
                    type="tool_call_delta",
                    tool_index=0,
                    tool_call=UnifiedToolCall(
                        "",
                        "",
                        json.dumps({"title": f"Issue {counter}", "body": "Test"}),
                    ),
                )
                yield UnifiedStreamEvent(type="done", stop_reason=StopReason.TOOL_USE)
            else:
                yield UnifiedStreamEvent(type="text_delta", text="Done.")
                yield UnifiedStreamEvent(type="done", stop_reason=StopReason.END_TURN)

        return chunks()

    monkeypatch.setattr(chat_service.AIApiClient, "stream_with_retry", stream)
    async with chat_db() as db:
        turn = await chat_service.admit_turn(
            db,
            conversation_id=dialogue,
            user=USER,
            request_id=request_id,
            message="Help",
            approval_mode=initial_mode,
        )
        queued = await chat_followups.enqueue(
            db,
            conversation_id=dialogue,
            owner_id=USER["user_id"],
            request_id=str(uuid.uuid4()),
            message="Later",
            delivery="queue",
            approval_mode="auto",
        )

    async def change_mode(mode, user=USER, turn_id=turn.id):
        async with chat_db() as db:
            return await edit_turn_approval(
                uuid.UUID(dialogue),
                uuid.UUID(turn_id),
                EditTurnApproval(approval_mode=mode),
                db,
                user,
            )

    statuses = []
    async with asyncio.timeout(15):
        async for event in chat_service.stream_turn(turn):
            if event["type"] == "admitted":
                assert event["approval_mode"] == initial_mode
            elif event["type"] == "tool":
                statuses.append(event["status"])
                if len(statuses) == 1:
                    with pytest.raises(HTTPException) as other:
                        await change_mode("bypass", OTHER)
                    assert other.value.status_code == 404
                    with pytest.raises(HTTPException) as stale:
                        await change_mode("bypass", turn_id=str(uuid.uuid4()))
                    assert stale.value.status_code == 409
                    receipt = await change_mode("bypass")
                    async with chat_db() as db:
                        detail = await chat_detail(
                            uuid.UUID(dialogue), offset=0, q="", db=db, user=USER
                        )
                    assert detail["active_pi_approval"] == receipt
                    resume[0].set()
                elif len(statuses) == 2:
                    await change_mode("ask")
                    resume[1].set()
            elif event["type"] == "done":
                assert event["status"] == "completed"
    assert statuses == ["approval_required", "completed", "approval_required"]
    assert len(reviews) == (initial_mode == "auto")
    performer.assert_called_once_with(
        repo, "propose_create_issue", {"title": "Issue 1", "body": "Test"}
    )
    decisions.assert_not_awaited()
    with pytest.raises(HTTPException) as finished:
        await change_mode("bypass")
    assert finished.value.status_code == 409
    async with chat_db() as db:
        actions = (
            await db.scalars(
                select(ChatAction)
                .where(ChatAction.turn_id == turn.id)
                .order_by(ChatAction.tool_call_id)
            )
        ).all()
        assert [(action.status, action.approval_source) for action in actions] == [
            ("pending", None),
            ("completed", "bypass"),
            ("pending", None),
        ]
        replay = await chat_service.admit_turn(
            db,
            conversation_id=dialogue,
            user=USER,
            request_id=request_id,
            message="Help",
            approval_mode=initial_mode,
        )
        assert replay.replayed
        followup = await chat_followups.start_queued(db, dialogue, queued.id, USER)
        assert followup.approval_mode == "auto"


@pytest.mark.parametrize(
    "paths",
    [
        ["../outside.txt"],
        [".git/config"],
        ["a\\b"],
        ["/absolute.txt"],
        ["docs/Readme", "docs/README"],
        ["docs/readme", "docs"],
        ["x\u202etxt"],
    ],
)
def test_commit_intent_rejects_invalid_or_ambiguous_paths(paths):
    args = dict(
        _COMMIT_PLAN, files=[{"path": path, "content": "text"} for path in paths]
    )
    with pytest.raises(ValueError, match="chat_commit_invalid_path"):
        chat_tools.validate_arguments("propose_commit", args)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "final_status", "error"),
    [
        ("success", "completed", None),
        ("default", "failed", "chat_commit_default_branch"),
        ("branch_changed", "failed", "chat_head_changed"),
        ("remote_cas", "failed", "chat_head_changed"),
        ("token_revoked", "failed", "chat_commit_rejected"),
        ("unverified", "unknown", "chat_action_outcome_unknown"),
        ("read_failure", "unknown", "chat_action_outcome_unknown"),
        ("special_file", "failed", "chat_commit_path_type"),
    ],
)
async def test_chat_commit_requires_approval_and_exact_head(
    chat_db, monkeypatch, outcome, final_status, error
):
    conversation = await create(chat_db, repo=True)
    branch = _COMMIT_PLAN["branch"]
    actor_auth = object()
    branch_ref = SimpleNamespace(
        ref=f"refs/heads/{branch}",
        object=SimpleNamespace(sha=_HEAD, type="commit"),
        node_id="repo-23-exact-ref-node",
    )
    target = SimpleNamespace(
        full_name="owner/project",
        id=23,
        default_branch="main",
        get_git_ref=Mock(return_value=branch_ref),
        get_git_commit=Mock(
            return_value=SimpleNamespace(tree=SimpleNamespace(sha="root"))
        ),
        get_git_tree=Mock(
            return_value=SimpleNamespace(
                truncated=False,
                tree=[SimpleNamespace(path="obsolete.txt", type="blob", mode="100644")],
            )
        ),
    )
    actor = SimpleNamespace(
        get_user=Mock(return_value=SimpleNamespace(login="OWNER")),
        get_repo=Mock(return_value=target),
        requester=SimpleNamespace(
            auth=SimpleNamespace(token="opaque-fixture-credential"),
            kwargs={"auth": actor_auth, "retry": 9},
        ),
        close=Mock(),
    )
    mutation = Mock()

    def commit_mutation(_method, _url, *, input):
        payload = input["variables"]["input"]
        assert payload == {
            "branch": {"id": branch_ref.node_id},
            "expectedHeadOid": _HEAD,
            "message": {"headline": _COMMIT_PLAN["message"]},
            "fileChanges": {
                "additions": [
                    {
                        "path": "docs/readme.txt",
                        "contents": base64.b64encode(b"Actual UTF-8 text\r\n").decode(),
                    }
                ],
                "deletions": [{"path": "obsolete.txt"}],
            },
            "clientMutationId": action_id,
        }
        if outcome == "read_failure":
            raise TimeoutError("opaque-fixture-credential")
        if outcome == "remote_cas":
            return {}, {
                "data": {"createCommitOnBranch": None},
                "errors": [{"type": "STALE_DATA"}],
            }
        if outcome == "token_revoked":
            return {}, {
                "data": {"createCommitOnBranch": None},
                "errors": [{"type": "FORBIDDEN"}],
            }
        response_ref = {
            "name": branch,
            "prefix": "refs/heads/",
            "repository": {"nameWithOwner": "owner/project"},
        }
        if outcome == "unverified":
            response_ref["name"] = "different-branch"
        return {}, {
            "data": {
                "createCommitOnBranch": {
                    "clientMutationId": action_id,
                    "commit": {"oid": _NEW_HEAD},
                    "ref": response_ref,
                }
            }
        }

    mutation.side_effect = commit_mutation
    requester_factory = Mock(
        return_value=SimpleNamespace(
            requestJsonAndCheck=mutation,
            graphql_url="https://api.github.com/graphql",
            close=Mock(),
        )
    )
    monkeypatch.setattr(github_write_service, "Requester", requester_factory)
    open_repository = AsyncMock(return_value=target)
    monkeypatch.setattr(chat_tools, "open_repository", open_repository)
    github_app = SimpleNamespace(get_user_client=AsyncMock(return_value=actor))
    monkeypatch.setattr(chat_tools, "GitHubAppClient", lambda: github_app)

    async def invoke_pending_plan(*, messages, tools, invoke_tool, **_rest):
        assert "propose_commit" in {item["function"]["name"] for item in tools}
        tool = await invoke_tool(
            {
                "id": "commit-call",
                "function": {
                    "name": "propose_commit",
                    "arguments": json.dumps(_COMMIT_PLAN),
                },
            }
        )
        assert tool.message["role"] == "tool" and not tool.is_error
        return SimpleNamespace(
            messages=[
                *messages,
                {"role": "assistant", "content": "Review and approve."},
            ],
            finish_reason="stop",
        )

    monkeypatch.setattr(
        chat_service,
        "get_platform_runtime",
        lambda: SimpleNamespace(available=lambda: True, run=invoke_pending_plan),
    )
    admitted = await admit(chat_db, conversation, "Propose a documentation commit")
    events = [item async for item in chat_service.stream_turn(admitted)]
    proposed = next(item for item in events if item["type"] == "tool")
    action_id = proposed["action_id"]
    assert proposed["status"] == "approval_required"
    assert events[-1]["status"] == "completed"
    requester_factory.assert_not_called()
    github_app.get_user_client.assert_not_awaited()

    async def decide(user=USER):
        async with chat_db() as db:
            return await chat_service.decide_action(
                db,
                conversation_id=conversation,
                action_id=action_id,
                user=user,
                approve=True,
            )

    with pytest.raises(chat_service.ChatError, match="chat_conversation_missing"):
        await decide(OTHER)
    open_repository.side_effect = chat_tools.RepositoryAccessError(
        "chat_repository_denied"
    )
    with pytest.raises(
        chat_tools.RepositoryAccessError, match="chat_repository_denied"
    ):
        await decide()
    open_repository.side_effect = None
    github_app.get_user_client.return_value = None
    with pytest.raises(
        chat_tools.RepositoryAccessError, match="chat_commit_user_access_required"
    ):
        await decide()
    github_app.get_user_client.return_value = actor
    assert not mutation.called
    if outcome == "default":
        target.default_branch = branch
    if outcome == "branch_changed":
        branch_ref.object.sha = _NEW_HEAD
    if outcome == "special_file":
        target.get_git_tree.return_value.tree[0].mode = "120000"

    accepted = await decide()
    assert await decide() == accepted
    assert accepted["status"] == final_status
    if error:
        assert accepted["result"] == {"error": error}
    else:
        assert accepted["result"] == {
            "branch": branch,
            "sha": _NEW_HEAD,
            "url": f"https://github.com/owner/project/commit/{_NEW_HEAD}",
        }
    async with chat_db() as db:
        stored = await db.get(ChatAction, action_id)
        assert stored.arguments == _COMMIT_PLAN
        assert stored.status == final_status
    if outcome in {"default", "branch_changed", "special_file"}:
        requester_factory.assert_not_called()
    else:
        requester_factory.assert_called_once_with(auth=actor_auth, retry=0)
        mutation.assert_called_once()
    actor.close.assert_called_once()


@pytest.mark.asyncio
async def test_expired_turn_can_be_replaced_and_old_finish_is_fenced(
    chat_db, monkeypatch
):
    monkeypatch.setattr(
        chat_service,
        "get_platform_runtime",
        lambda: SimpleNamespace(available=lambda: True),
    )
    conversation = await create(chat_db)
    old = await admit(chat_db, conversation)
    with pytest.raises(chat_service.ChatError, match="chat_turn_in_progress"):
        await admit(chat_db, conversation, "Busy")
    async with chat_db() as db:
        row = await db.get(ChatConversation, conversation)
        row.active_until = now_utc() - timedelta(seconds=1)
        await db.commit()
    new = await admit(chat_db, conversation, "Continue")
    await chat_service._finish_turn(old, "completed", "old", None)
    async with chat_db() as db:
        turns = (await db.scalars(select(ChatTurn))).all()
        assert [(row.id, row.status) for row in turns] == [
            (old.id, "failed"),
            (new.id, "running"),
        ]
        assert (await db.get(ChatConversation, conversation)).active_turn_id == new.id


@pytest.mark.asyncio
async def test_closing_stream_releases_its_turn(chat_db, monkeypatch):
    monkeypatch.setattr(
        chat_service,
        "get_platform_runtime",
        lambda: SimpleNamespace(available=lambda: True),
    )
    monkeypatch.setattr(
        chat_service, "_run_chat", AsyncMock(side_effect=lambda *_: asyncio.sleep(300))
    )
    conversation = await create(chat_db)
    turn = await admit(chat_db, conversation)
    stream = chat_service.stream_turn(turn)
    assert (await anext(stream))["turn_id"] == turn.id
    await stream.aclose()
    async with chat_db() as db:
        assert (await db.get(ChatTurn, turn.id)).status == "cancelled"
        assert (await db.get(ChatConversation, conversation)).active_turn_id is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode", ["pending", "settling", "sending_body", "sending_start"]
)
async def test_http_disconnect_releases_chat_turn(chat_db, monkeypatch, mode):
    while_settling = mode == "settling"
    failed_write = mode in {"sending_body", "sending_start"}
    ready_for_disconnect = asyncio.Event()
    disconnect = asyncio.Event()
    release_settlement = asyncio.Event()

    async def run_chat(*_):
        if not while_settling:
            ready_for_disconnect.set()
            await asyncio.Future()
        return "Complete response", "stop"

    async def settle_billing(_status):
        if while_settling:
            ready_for_disconnect.set()
            await release_settlement.wait()
        await asyncio.sleep(0)

    async def receive():
        await ready_for_disconnect.wait()
        disconnect.set()
        return {"type": "http.disconnect"}

    async def send(message):
        if mode == "sending_body" and message["type"] == "http.response.body":
            await ready_for_disconnect.wait()
            disconnect.set()
            raise OSError("test channel closed during body")
        if mode == "sending_start" and message["type"] == "http.response.start":
            disconnect.set()
            raise OSError("test channel closed during headers")

    monkeypatch.setattr(
        chat_service,
        "get_platform_runtime",
        lambda: SimpleNamespace(available=lambda: True),
    )
    monkeypatch.setattr(chat_service, "_run_chat", run_chat)
    monkeypatch.setattr(chat_service, "finish_billing_operation", settle_billing)
    conversation = await create(chat_db)
    async with chat_db() as db:
        response = await send_turn(
            uuid.UUID(conversation),
            SendTurn(request_id=uuid.uuid4(), message="Hello"),
            Request({"type": "http"}),
            db=db,
            user=USER,
        )
    request = asyncio.create_task(
        response(
            {
                "type": "http",
                "asgi": {"spec_version": "2.4" if failed_write else "2.3"},
            },
            receive,
            send,
        )
    )
    await asyncio.wait_for(disconnect.wait(), timeout=5)
    await asyncio.sleep(0)
    release_settlement.set()
    if failed_write:
        with pytest.raises(ClientDisconnect):
            await asyncio.wait_for(request, timeout=5)
    else:
        await asyncio.wait_for(request, timeout=5)

    async with chat_db() as db:
        turn = await db.scalar(
            select(ChatTurn).where(ChatTurn.conversation_id == conversation)
        )
        assert turn.status == ("completed" if while_settling else "cancelled")
        assert (await db.get(ChatConversation, conversation)).active_turn_id is None
        if mode == "sending_start":
            assert not ready_for_disconnect.is_set()


def test_images_require_exact_file_type():
    output = BytesIO()
    with Image.new("RGB", (2, 2)) as image:
        image.save(output, format="PNG")
    content = base64.b64encode(output.getvalue()).decode()
    chat_service.validate_image(content, "image/png")
    with pytest.raises(chat_service.ChatError, match="chat_invalid_image"):
        chat_service.validate_image(content, "image/webp")


@pytest.mark.asyncio
async def test_chat_reports_upstream_response_inactivity(chat_db, monkeypatch):
    monkeypatch.setattr(
        chat_service,
        "get_platform_runtime",
        lambda: SimpleNamespace(available=lambda: True),
    )

    async def stall(*_args):
        raise RuntimeError("provider failed") from httpx.ReadTimeout("idle")

    monkeypatch.setattr(chat_service, "_run_chat", stall)
    conversation = await create(chat_db)
    turn = await admit(chat_db, conversation)
    events = [event async for event in chat_service.stream_turn(turn)]
    assert events[-1]["error"] == "chat_response_idle_timeout"
