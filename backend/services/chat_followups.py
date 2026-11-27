"""Owner-scoped delivery of queued messages and native turn guidance."""

import hashlib
import json
from typing import Literal
from uuid import uuid4

from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError

from backend.core.time_service import now_utc
from backend.models import database
from backend.models.chat_models import ChatFollowup, ChatTurn
from backend.services.chat_execution_scope import ChatComposerRuntime

FollowupDelivery = Literal["steer", "queue"]


async def _owned_conversation(db, conversation_id, owner_id):
    from backend.services.chat_service import get_conversation

    return await get_conversation(db, conversation_id, owner_id, locked=True)


def pending_rows(conversation_id):
    return (
        select(ChatFollowup)
        .where(
            ChatFollowup.conversation_id == conversation_id,
            ChatFollowup.state == "pending",
        )
        .order_by(ChatFollowup.position)
    )


async def enqueue(
    db,
    *,
    conversation_id,
    owner_id,
    request_id,
    message,
    delivery,
    model_option_id=None,
    reasoning_effort=None,
    approval_mode="ask",
    runtime_backend: ChatComposerRuntime = "pi",
):
    from backend.services.chat_service import CHAT_APPROVAL_MODES, ChatError

    conversation = await _owned_conversation(db, conversation_id, owner_id)
    if conversation.archived_at is not None:
        raise ChatError(409, "chat_conversation_archived")
    if approval_mode not in CHAT_APPROVAL_MODES:
        raise ChatError(422, "chat_approval_mode_unavailable")
    if delivery == "steer":
        approval_mode = "ask"
    if runtime_backend in ("opencode", "claude_code"):
        from backend.services.chat_native_text import text_error_code, validate_message

        if (
            delivery != "queue"
            or approval_mode != "ask"
            or reasoning_effort is not None
        ):
            raise ChatError(422, text_error_code(runtime_backend, "text_required"))
        validate_message(message, runtime_backend)
    intent = (message, delivery, model_option_id, reasoning_effort)
    if approval_mode != "ask":
        intent += (approval_mode,)
    if runtime_backend != "pi":
        intent += (runtime_backend,)
    digest = hashlib.sha256(json.dumps(intent, ensure_ascii=False).encode()).hexdigest()
    lookup = select(ChatFollowup).where(
        ChatFollowup.conversation_id == conversation_id,
        ChatFollowup.request_id == request_id,
    )
    existing = await db.scalar(lookup)
    if existing is not None:
        if existing.intent_digest != digest:
            raise ChatError(409, "chat_request_conflict")
        return existing
    if (
        await db.scalar(
            select(ChatTurn.id).where(
                ChatTurn.conversation_id == conversation_id,
                ChatTurn.request_id == request_id,
            )
        )
        is not None
    ):
        raise ChatError(409, "chat_request_conflict")
    turn = None
    if delivery == "steer":
        if conversation.active_until and conversation.active_until > now_utc():
            turn = conversation.active_turn_id
        if (
            turn is not None
            and await db.scalar(
                select(ChatTurn.id).where(
                    ChatTurn.id == turn,
                    or_(
                        ChatTurn.codex_image_digest.is_not(None),
                        ChatTurn.runtime_pin.is_not(None),
                    ),
                )
            )
            is not None
        ):
            raise ChatError(409, "chat_native_steering_unavailable")
        if turn is None:
            delivery = "queue"
    last_position = await db.scalar(
        select(func.max(ChatFollowup.position)).where(
            ChatFollowup.conversation_id == conversation_id
        )
    )
    row = ChatFollowup(
        id=str(uuid4()),
        conversation_id=conversation_id,
        request_id=request_id,
        position=(last_position or 0) + 1,
        intent_digest=digest,
        message=message,
        delivery=delivery,
        state="pending",
        turn_id=turn,
        model_option_id=model_option_id,
        reasoning_effort=reasoning_effort,
        approval_mode=approval_mode,
        runtime_backend=runtime_backend,
    )
    db.add(row)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        existing = await db.scalar(lookup)
        if existing is None:
            raise
        if existing.intent_digest != digest:
            raise ChatError(409, "chat_request_conflict") from None
        return existing
    return row


async def list_pending(db, conversation_id, owner_id):
    from backend.services.chat_service import get_conversation

    conversation = await get_conversation(db, conversation_id, owner_id)
    live_turn = (
        conversation.active_turn_id
        if conversation.active_until and conversation.active_until > now_utc()
        else None
    )
    rows = (await db.scalars(pending_rows(conversation_id).limit(40))).all()
    return [
        {
            "id": row.id,
            "message": row.message,
            "state": row.state,
            "runtime_backend": row.runtime_backend,
            "delivery": "queue"
            if row.delivery == "steer" and row.turn_id != live_turn
            else row.delivery,
        }
        for row in rows
    ]


async def start_queued(db, conversation_id, followup_id, user, *, native_text_routes=None):
    from backend.services.chat_service import ChatError, admit_turn

    conversation = await _owned_conversation(db, conversation_id, user["user_id"])
    if (
        conversation.active_turn_id
        and conversation.active_until
        and conversation.active_until <= now_utc()
    ):
        await promote_pending_guidance(db, conversation.active_turn_id)
    row = await db.get(ChatFollowup, followup_id, with_for_update=True)
    if row is None or row.conversation_id != conversation_id or row.delivery != "queue":
        raise ChatError(404, "chat_followup_not_found")
    if row.state == "cancelled":
        raise ChatError(409, "chat_followup_cancelled")
    if row.state == "pending":
        next_row = await db.scalar(
            pending_rows(conversation_id)
            .where(ChatFollowup.delivery == "queue")
            .limit(1)
        )
        if next_row is None or next_row.id != followup_id:
            raise ChatError(409, "chat_followup_queue_order")
    return await admit_turn(
        db,
        conversation_id=conversation_id,
        user=user,
        request_id=row.request_id,
        message=row.message,
        model_option_id=row.model_option_id,
        reasoning_effort=row.reasoning_effort,
        approval_mode=row.approval_mode,
        runtime_backend=row.runtime_backend,
        native_text_route=(native_text_routes or {}).get(row.runtime_backend),
        queued_followup=row,
    )


async def cancel_pending(db, conversation_id, followup_id, owner_id):
    from backend.services.chat_service import ChatError

    await _owned_conversation(db, conversation_id, owner_id)
    row = await db.get(ChatFollowup, followup_id, with_for_update=True)
    if row is None or row.conversation_id != conversation_id:
        raise ChatError(404, "chat_followup_not_found")
    if row.state == "delivered":
        raise ChatError(409, "chat_followup_delivered")
    row.state = "cancelled"
    await db.commit()


async def take_guidance(admission):
    """Deliver at most one stored instruction at a native turn boundary."""
    async with database.async_session() as db:
        conversation = await _owned_conversation(
            db, admission.conversation_id, admission.user_id
        )
        if (
            conversation.archived_at is not None
            or conversation.active_turn_id != admission.id
            or conversation.active_until is None
            or conversation.active_until <= now_utc()
        ):
            return None
        row = await db.scalar(
            pending_rows(admission.conversation_id)
            .where(
                ChatFollowup.delivery == "steer",
                ChatFollowup.turn_id == admission.id,
            )
            .limit(1)
            .with_for_update()
        )
        if row is None:
            return None
        row.state = "delivered"
        await db.commit()
        return {"id": row.id, "message": row.message}


async def promote_pending_guidance(db, turn_id):
    await db.execute(
        update(ChatFollowup)
        .where(
            ChatFollowup.turn_id == turn_id,
            ChatFollowup.delivery == "steer",
            ChatFollowup.state == "pending",
        )
        .values(turn_id=None, delivery="queue")
    )


async def delivered_guidance(db, turn_ids):
    if not turn_ids:
        return {}
    rows = await db.execute(
        select(ChatFollowup.turn_id, ChatFollowup.message)
        .where(
            ChatFollowup.turn_id.in_(turn_ids),
            ChatFollowup.delivery == "steer",
            ChatFollowup.state == "delivered",
        )
        .order_by(ChatFollowup.position)
    )
    guidance = {}
    for turn_id, message in rows:
        guidance.setdefault(turn_id, []).append(message)
    return guidance
