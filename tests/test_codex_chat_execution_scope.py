"""The Codex Chat carrier uses existing owner leases and a durable workspace pin."""

import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from pydantic import ValidationError

from backend.core.ai_protocol.errors import ReviewCancelledError
from backend.core.time_service import now_utc
from backend.models.chat_models import ChatConversation, ChatTurn
from backend.models.service_execution_models import ServiceExecutionOwnership
from backend.models.telegram_models import TelegramUser
from backend.services.agent_team.sandbox_client import SandboxExecutionConfig
from backend.services.billing_context import BillingContext, bind_billing_context
from backend.services.chat_execution_scope import ChatExecutionScope
from backend.services.codex_deployment import AppCodexEnrollment
from backend.services.codex_registration_authority import CodexRegistrationAuthority
from backend.services.codex_responses_meter import CodexResponsesIdentity
from backend.services.service_execution_capacity import ExecutionOwnership
from sandboxer.src.sakura_ai_sandboxer.codex_enrollment import (
    ENROLLMENT_SCHEMA,
    PINNED_RELEASE,
    _enrollment_fields,
    codex_chat_provider_call_id,
    codex_provider_call_id,
)
from sandboxer.src.sakura_ai_sandboxer.codex_tool_policy import (
    CodexChatScope,
    CodexReadToolSpec,
)
from sandboxer.src.sakura_ai_sandboxer.managed_provider_broker import (
    RegisteredProviderStart,
)
from tests.test_chat_service import chat_db as chat_db_fixture
from tests.test_codex_responses_meter import _SCOPE, _upstream_candidate

chat_db = chat_db_fixture

IMAGE = "sha256:" + "a" * 64
WORKSPACE = "codex-chat-fixture"
TOOL = CodexReadToolSpec(
    name="sakura_cloud_task_evidence",
    description="Read a task publication receipt.",
    input_schema={"type": "object", "properties": {}, "additionalProperties": False},
)


def test_chat_enrollment_is_an_explicit_subset_of_read_tools():
    manifest = {
        "schema": ENROLLMENT_SCHEMA,
        "release": PINNED_RELEASE,
        "image_digest": IMAGE,
        "model_id": _SCOPE.model_id,
        "app_uid": 0,
        "app_gid": 0,
        "daemon_uid": 0,
        "daemon_gid": 0,
        "socket_group": 9473,
    }
    assert not _enrollment_fields(json.dumps(manifest).encode()).get("chat_read_tools")
    with pytest.raises(ValueError):
        _enrollment_fields(json.dumps({**manifest, "chat_read_tools": True}).encode())
    assert _enrollment_fields(
        json.dumps({**manifest, "read_tools": True, "chat_read_tools": True}).encode()
    )["chat_read_tools"]


def test_registered_chat_carrier_is_exclusive_and_chains_distinct_billing_slots():
    chat = CodexChatScope(conversation_id=str(uuid4()), turn_id=str(uuid4()))
    scope = {
        "backend": "codex_app_server",
        "request_id": "a" * 32,
        "workspace_key": WORKSPACE,
        "lease_fingerprint": "b" * 64,
        "image_digest": IMAGE,
        "model_id": _SCOPE.model_id,
        "read_idle_seconds": 2.0,
    }
    legacy = RegisteredProviderStart(**scope, task_id=1, execution_round=0)
    assert legacy.model_dump(exclude_none=True) == {
        **scope,
        "task_id": 1,
        "execution_round": 0,
    }
    assert legacy.provider_call_id() == codex_provider_call_id(
        1, 0, scope["request_id"]
    )
    registration = RegisteredProviderStart(**scope, chat=chat, read_tool=TOOL)
    assert registration.provider_call_id() == codex_chat_provider_call_id(
        chat.conversation_id, chat.turn_id, scope["request_id"]
    )
    assert registration.provider_call_id(continuation=True) not in {
        registration.provider_call_id(),
        legacy.provider_call_id(),
    }
    assert "task_id" not in registration.model_dump(exclude_none=True)
    for denied in (
        {"chat": chat},
        {"chat": chat, "read_tool": TOOL, "task_id": 1},
        {"chat": chat, "read_tool": TOOL, "execution_round": 0},
        {"chat": chat, "read_tool": TOOL.model_copy(update={"name": "sakura_other"})},
        {
            "chat": {"conversation_id": "invalid", "turn_id": chat.turn_id},
            "read_tool": TOOL,
        },
        {"task_id": 1},
    ):
        with pytest.raises(ValidationError):
            RegisteredProviderStart(**scope, **denied)


def test_chat_meter_cannot_borrow_the_agent_or_another_turn_carrier():
    chat = CodexChatScope(conversation_id=str(uuid4()), turn_id=str(uuid4()))
    identity = CodexResponsesIdentity(
        None, "session", "provider-request", _SCOPE.model_id, chat
    )
    source = {
        "chat_conversation_id": chat.conversation_id,
        "chat_turn_id": chat.turn_id,
    }
    assert identity.matches_billing(BillingContext(1, chat.turn_id, "chat", source))
    assert not identity.matches_billing(BillingContext(1, str(uuid4()), "chat", source))
    assert not identity.matches_billing(
        BillingContext(1, chat.turn_id, "agent", source)
    )
    assert not CodexResponsesIdentity(
        1, "session", "provider-request", _SCOPE.model_id, chat
    ).matches_billing(BillingContext(1, chat.turn_id, "chat", source))


@pytest.mark.parametrize(
    "revoked", ["turn", "owner", "repo", "workspace", "runtime", "actor"]
)
@pytest.mark.asyncio
async def test_chat_registration_requires_both_sql_leases_and_exact_scope(
    chat_db, revoked
):
    conversation_id, turn_id = str(uuid4()), str(uuid4())
    expires = now_utc() + timedelta(minutes=5)
    owner = ExecutionOwnership("e" * 32, turn_id, "chat", "fixture-worker", 60)
    scope = ChatExecutionScope(
        conversation_id, turn_id, 1, "owner", "owner/project", "23", "ask"
    )
    billing = BillingContext(
        1,
        turn_id,
        "chat",
        {"chat_turn_id": turn_id, "chat_conversation_id": conversation_id},
    )
    async with chat_db() as db:
        db.add(
            ChatConversation(
                id=conversation_id,
                owner_id=1,
                title="Scoped inspection",
                repository=scope.repository,
                repository_id=scope.repository_id,
                active_turn_id=turn_id,
                active_until=expires,
            )
        )
        db.add(
            ChatTurn(
                id=turn_id,
                conversation_id=conversation_id,
                request_id=str(uuid4()),
                request_digest="d" * 64,
                message="Inspect publication",
                status="running",
                codex_image_digest=IMAGE,
                codex_workspace_key=WORKSPACE,
            )
        )
        db.add(
            ServiceExecutionOwnership(
                token=owner.token,
                operation_id=turn_id,
                feature="chat",
                owner_id=owner.owner_id,
                user_id=1,
                state="running",
                expires_at=expires,
            )
        )
        await db.commit()

    authority = CodexRegistrationAuthority()
    sent = []

    async def request(method, path, body, **_kwargs):
        if path.endswith("/registered"):
            sent.append(body)
            assert await authority.authorize(body)
            return {
                "data": {
                    "backend": "codex_app_server",
                    "request_id": body["request_id"],
                    "session_token": "t" * 43,
                }
            }
        assert path.endswith("/cancel")
        return {"data": {}}

    runner = SimpleNamespace(
        config=SandboxExecutionConfig(
            deploy_mode="image",
            expected_runner_image_digest="ghcr.io/example/runner@sha256:" + "f" * 64,
        ),
        workspace_key=WORKSPACE,
        _request=AsyncMock(side_effect=request),
    )
    candidate = _upstream_candidate()
    policy = SimpleNamespace(image_digest=IMAGE, admits=Mock(return_value=True))
    enrollment = AppCodexEnrollment(policy, runner.config.socket_path, authority)
    with bind_billing_context(billing):
        control = enrollment.create_control(
            runner,
            chat=scope,
            owner=owner,
            candidate=candidate,
            read_tool=TOOL,
            session_factory=chat_db,
        )
        policy.admits.assert_called_once_with(
            image_digest=IMAGE,
            model_id=candidate.model.model_id,
            read_tool_requested=True,
            chat_requested=True,
            workspace_mode=None,
        )
        registration = await control.open()
        assert sent[0]["image_digest"] == IMAGE
        assert sent[0]["chat"] == {
            "conversation_id": conversation_id,
            "turn_id": turn_id,
        }
        assert "task_id" not in sent[0] and "execution_round" not in sent[0]
        assert "workspace_mode" not in sent[0]
        assert "repository" not in sent[0]["chat"]
        async with chat_db() as db:
            if revoked in {"turn", "repo"}:
                row = await db.get(ChatConversation, conversation_id)
                if revoked == "turn":
                    row.active_until = now_utc() - timedelta(seconds=1)
                else:
                    row.repository_id = "elsewhere"
            elif revoked in {"workspace", "runtime"}:
                row = await db.get(ChatTurn, turn_id)
                if revoked == "workspace":
                    row.codex_workspace_key = "changed-workspace"
                else:
                    row.codex_image_digest = "sha256:" + "b" * 64
            elif revoked == "actor":
                (await db.get(TelegramUser, 1)).is_active = False
            else:
                (
                    await db.get(ServiceExecutionOwnership, owner.token)
                ).state = "released"
            await db.commit()
        assert not await authority.authorize(sent[0])
        with pytest.raises(ReviewCancelledError):
            await control.open()
        await control.close(registration)
