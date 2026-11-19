"""Consent, source and lease invariants for automatic Chat memory suggestions."""

import asyncio
from contextlib import asynccontextmanager
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, update

from backend.core.time_service import now_utc
from backend.models.chat_models import ChatTurn, UserMemory
from backend.models.telegram_models import TelegramUser
from backend.services import chat_memory_suggestions as suggestions
from backend.services import (
    chat_service,
    chat_tools,
    memory_review,
    user_memory_service,
)
from backend.services.ai_reviewer.api_client import AIApiClient
from backend.services.billing_context import get_billing_context
from backend.services.memory_review import Candidate
from tests.test_chat_memory import memory_http as memory_http_fixture
from tests.test_chat_service import admit, create
from tests.test_chat_service import chat_db as chat_db_fixture

chat_db = chat_db_fixture
memory_http = memory_http_fixture


@pytest.fixture
def native_chat(monkeypatch):
    monkeypatch.setattr(
        chat_service,
        "get_platform_runtime",
        lambda: SimpleNamespace(available=lambda: True),
    )
    settled = AsyncMock()
    monkeypatch.setattr(suggestions, "finish_billing_operation", settled)
    return settled


async def consent(http, csrf, conversation, enabled, *, owner=1):
    return await http.put(
        f"/chat/conversations/{conversation}/memories/suggestions",
        json={"enabled": enabled},
        headers={**csrf, "X-Fixture-Owner": str(owner)},
    )


async def complete(factory, conversation, message):
    admission = await admit(factory, conversation, message)
    await chat_service._record_tool(admission, [{"content": "Tool-only content."}])
    assert await chat_service._finish_turn(
        admission, "completed", "Assistant-only content.", None
    )
    return admission


@pytest.mark.asyncio
async def test_chat_commit_admits_only_one_fenced_suggestion_and_owner_pays(
    memory_http,
    chat_db,
    native_chat,
    monkeypatch,
):
    http, csrf = memory_http
    conversation = await create(chat_db)
    old = await admit(chat_db, conversation, "My old preference before opting in.")
    assert (await consent(http, csrf, conversation, True, owner=2)).status_code == 404
    assert (await consent(http, csrf, conversation, True)).status_code == 200
    assert await chat_service._finish_turn(old, "completed", "Done", None)
    chosen = await complete(
        chat_db, conversation, "I use two spaces for YAML examples."
    )
    skipped = await complete(chat_db, conversation, "I use dark mode for YAML editors.")
    async with chat_db() as db:
        assert (await db.get(ChatTurn, old.id)).memory_status is None
        assert (await db.get(ChatTurn, chosen.id)).memory_status == "pending"
        assert (await db.get(ChatTurn, skipped.id)).memory_status == "skipped"

    calls = []

    async def review(evidence, policy, **kwargs):
        calls.append(get_billing_context())
        assert evidence == "I use two spaces for YAML examples."
        assert "Tool-only" not in evidence and "Assistant-only" not in evidence
        assert kwargs == {"require_native": True, "reject_redacted_result": True}
        return Candidate(
            content="Use two spaces for YAML.", evidence="two spaces for YAML"
        )

    monkeypatch.setattr(suggestions, "run_memory_review", review)
    await suggestions.recover_chat_memory_batch()
    await suggestions.recover_chat_memory_batch()
    assert len(calls) == 1
    assert calls[0].user_id == 1 and calls[0].feature == "chat"
    assert calls[0].operation_id != chosen.id
    assert calls[0].source["chat_turn_id"] == chosen.id
    native_chat.assert_awaited_once_with("completed")
    async with chat_db() as db:
        record = await db.scalar(select(UserMemory))
        assert (record.owner_id, record.status, record.origin) == (
            1,
            "candidate",
            "automatic",
        )
        assert (
            record.source_turn_id == chosen.id
            and record.evidence == "two spaces for YAML"
        )
        assert (
            await user_memory_service.personal_memory_context(
                db, user_memory_service.UserMemoryScope(1, None), "YAML"
            )
            == []
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("revoke_by", ["owner", "delete", "repo_permission"])
async def test_revocation_fences_inflight_review(
    memory_http, chat_db, native_chat, monkeypatch, revoke_by
):
    http, csrf = memory_http
    has_repo = revoke_by == "repo_permission"
    conversation = await create(chat_db, repo=has_repo)
    allowed = True

    async def repo(*args, **kwargs):
        if not allowed:
            raise chat_tools.RepositoryAccessError("chat_repository_denied")
        return SimpleNamespace(id=23, full_name="owner/project")

    monkeypatch.setattr(chat_tools, "open_repository", repo)
    assert (await consent(http, csrf, conversation, True)).status_code == 200
    turn = await complete(chat_db, conversation, "I prefer strict TypeScript checks.")
    entered, release = asyncio.Event(), asyncio.Event()

    async def review(*args, **kwargs):
        entered.set()
        await release.wait()
        return Candidate(
            content="Use strict TypeScript checks.", evidence="strict TypeScript checks"
        )

    monkeypatch.setattr(suggestions, "run_memory_review", review)
    task = asyncio.create_task(suggestions.process_chat_memory_suggestion(turn.id))
    try:
        await asyncio.wait_for(entered.wait(), timeout=3)
        if revoke_by == "owner":
            assert (await consent(http, csrf, conversation, False)).status_code == 200
            assert (await consent(http, csrf, conversation, True)).status_code == 200
        elif revoke_by == "delete":
            assert (
                await http.delete(f"/chat/conversations/{conversation}", headers=csrf)
            ).status_code == 200
        else:
            allowed = False
    finally:
        release.set()
    await asyncio.wait_for(task, timeout=3)
    async with chat_db() as db:
        state = await db.get(ChatTurn, turn.id)
        assert state.memory_status == "revoked" and state.memory_claim_token is None
        assert await db.scalar(select(UserMemory)) is None


@pytest.mark.asyncio
async def test_recognized_credentials_and_mismatched_provenance_never_publish(
    memory_http,
    chat_db,
    native_chat,
    monkeypatch,
):
    http, csrf = memory_http
    conversation = await create(chat_db)
    assert (await consent(http, csrf, conversation, True)).status_code == 200
    private = await complete(
        chat_db, conversation, "Authorization: Bearer opaque-local-credential"
    )
    review = AsyncMock(
        return_value=Candidate(
            content="Unsupported fact.", evidence="Assistant-only content."
        )
    )
    monkeypatch.setattr(suggestions, "run_memory_review", review)
    await suggestions.process_chat_memory_suggestion(private.id)
    review.assert_not_awaited()
    native_chat.assert_not_awaited()
    source = await complete(chat_db, conversation, "I prefer strict TypeScript checks.")
    await suggestions.process_chat_memory_suggestion(source.id)
    review.assert_awaited_once()
    async with chat_db() as db:
        assert (
            await db.get(ChatTurn, private.id)
        ).memory_error_code == "source_not_eligible"
        assert (await db.get(ChatTurn, source.id)).memory_status == "declined"
        assert await db.scalar(select(UserMemory)) is None


@pytest.mark.asyncio
async def test_backoff_and_expired_claim_fencing(
    memory_http, chat_db, native_chat, monkeypatch
):
    http, csrf = memory_http
    conversation = await create(chat_db)
    assert (await consent(http, csrf, conversation, True)).status_code == 200
    turn = await complete(chat_db, conversation, "I prefer small test fixtures.")
    unavailable = AsyncMock(side_effect=RuntimeError("temporary provider failure"))
    monkeypatch.setattr(suggestions, "run_memory_review", unavailable)
    await suggestions.process_chat_memory_suggestion(turn.id)
    await suggestions.process_chat_memory_suggestion(turn.id)
    unavailable.assert_awaited_once()
    async with chat_db() as db:
        state = await db.get(ChatTurn, turn.id)
        assert state.memory_status == "pending" and state.memory_attempts == 1
        assert state.memory_ready_at > now_utc()
        await db.execute(
            update(ChatTurn)
            .where(ChatTurn.id == turn.id)
            .values(memory_ready_at=now_utc() - timedelta(seconds=1))
        )
        await db.commit()
    old = await suggestions._claim_turn(turn.id)
    assert old.attempts == 2
    async with chat_db() as db:
        await db.execute(
            update(ChatTurn)
            .where(ChatTurn.id == turn.id)
            .values(memory_ready_at=now_utc() - timedelta(seconds=1))
        )
        await db.commit()
    latest = await suggestions._claim_turn(turn.id)
    assert latest.attempts == 3 and latest.token != old.token
    candidate = Candidate(
        content="Use small test fixtures.", evidence="small test fixtures"
    )
    await suggestions._finish(old, "ready", None, candidate)
    async with chat_db() as db:
        assert await db.scalar(select(UserMemory)) is None
    await suggestions._finish(latest, "ready", None, candidate)
    async with chat_db() as db:
        assert (await db.get(ChatTurn, turn.id)).memory_status == "ready"
        assert (await db.scalar(select(UserMemory))).status == "candidate"


@pytest.mark.asyncio
async def test_inactive_owner_revokes_queue_and_enqueue_failure_preserves_chat(
    memory_http,
    chat_db,
    native_chat,
    monkeypatch,
):
    http, csrf = memory_http
    conversation = await create(chat_db)
    assert (await consent(http, csrf, conversation, True)).status_code == 200
    turn = await complete(chat_db, conversation, "I keep YAML examples minimal.")
    async with chat_db() as db:
        await db.execute(
            update(TelegramUser).where(TelegramUser.id == 1).values(is_active=False)
        )
        await db.commit()
    await suggestions.recover_chat_memory_batch()
    native_chat.assert_not_awaited()
    async with chat_db() as db:
        assert (await db.get(ChatTurn, turn.id)).memory_status == "revoked"
    enqueue = AsyncMock(side_effect=RuntimeError("optional queue failure"))
    monkeypatch.setattr(chat_service, "enqueue_completed_turn", enqueue)
    delivered = await complete(chat_db, conversation, "Another authored message.")
    enqueue.assert_awaited_once()
    async with chat_db() as db:
        row = await db.get(ChatTurn, delivered.id)
        assert row.status == "completed" and row.answer == "Assistant-only content."
        assert row.memory_status is None


@pytest.mark.asyncio
async def test_shared_native_memory_review_validates_quotes_and_uses_no_tools(
    monkeypatch,
):
    @asynccontextmanager
    async def scope(feature, *, admit_billing):
        assert feature == "memory_reflection" and not admit_billing
        yield

    available = True

    async def run(**kwargs):
        assert kwargs["tools"] == [] and kwargs["max_turns"] == 1
        message = await kwargs["invoke_model"](kwargs["messages"], [])
        return SimpleNamespace(messages=[message], finish_reason="stop")

    response = SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(
                    content='{"content":"Use tabs.", "evidence":"I prefer tabs"}',
                )
            )
        ]
    )
    send = AsyncMock(return_value=response)
    close = AsyncMock()
    monkeypatch.setattr(AIApiClient, "call_with_retry", send)
    monkeypatch.setattr(AIApiClient, "aclose", close)
    monkeypatch.setattr(memory_review, "service_execution_scope", scope)
    monkeypatch.setattr(
        memory_review,
        "get_platform_runtime",
        lambda: SimpleNamespace(available=lambda: available, run=run),
    )
    result = await memory_review.run_memory_review(
        "I prefer tabs.", "Use only this message.", require_native=True
    )
    assert result == Candidate(content="Use tabs.", evidence="I prefer tabs")
    assert send.await_args.kwargs["role"] == "summary"
    assert "output_token_cap" not in send.await_args.kwargs
    assert send.await_args.kwargs["messages"][-1] == {
        "role": "user",
        "content": "I prefer tabs.",
    }
    assert (
        await memory_review.run_memory_review(
            "I prefer spaces.", "Use only this message.", require_native=True
        )
    ) is None
    available = False
    with pytest.raises(RuntimeError, match="runtime is unavailable"):
        await memory_review.run_memory_review(
            "I prefer tabs.", "Use only this message.", require_native=True
        )
    assert send.await_count == 2
    assert close.await_count == 3
