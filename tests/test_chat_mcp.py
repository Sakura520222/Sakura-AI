"""Chat MCP consent, actor scope and bound input through the real Chat turn path."""

import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from backend.core.ai_protocol.models import (
    StopReason,
    UnifiedStreamEvent,
    UnifiedToolCall,
)
from backend.models.chat_models import ChatConversation, ChatTurn
from backend.models.telegram_models import TelegramUser
from backend.services import chat_mcp, chat_service, chat_tools
from backend.services.agent_team.capability_policy import PolicySnapshot
from backend.services.agent_team.mcp_runtime import MCPRuntime, tool_name
from backend.services.agent_team.plugin_config import (
    parse_harness_plugins,
    save_plugin_config,
)
from tests import test_chat_service as fixtures

chat_db = fixtures.chat_db
_BOUND_TOOL = tool_name("fixture", "read_summary")


def settings(*, granted=True):
    return {
        "version": 1,
        "mcp": {
            "servers": [
                {
                    "id": "fixture",
                    "url": "https://example.test/mcp",
                    "default_policy": {"read_only": True},
                    "tools": {
                        "read_summary": {"read_only": True},
                        "lookup": {"read_only": True},
                        "write": {"read_only": False},
                    },
                }
            ]
        },
        "mcp_repository_scopes": {"fixture": ["owner/project"]},
        "mcp_chat_grants": [
            {
                "server_id": "fixture",
                "user_id": 1,
                "repository_id": "23",
                "tool_names": ["read_summary", "lookup", "write"],
            }
        ]
        if granted
        else [],
    }


def test_chat_projection_requires_exact_persisted_user_repository_and_tool_scope():
    def project(config, user=1, repo_id="23", repo_name="owner/project"):
        return chat_mcp.project_chat_mcp(
            parse_harness_plugins(config),
            user_id=user,
            repository=repo_name,
            repository_id=repo_id,
        )

    assert project(settings(granted=False)).servers == ()
    assert project(settings(), user=2).servers == ()
    assert project(settings(), repo_id="24").servers == ()
    assert project(settings(), repo_name="owner/other").servers == ()
    (granted,) = project(settings()).servers
    assert not granted.default_policy.enabled
    assert set(granted.tools) == {"read_summary", "lookup"}


@pytest.mark.asyncio
async def test_grant_preview_reflects_registry_changes_without_tool_discovery(
    chat_db, monkeypatch
):
    discover = AsyncMock(side_effect=AssertionError("preview must not open MCP"))
    monkeypatch.setattr(MCPRuntime, "discover", discover)
    eligible = chat_mcp.chat_mcp_reads_granted
    async with chat_db() as db:
        await save_plugin_config(db, settings(), "autonomous")
    scope = {"repository": "owner/project", "repository_id": "23"}
    assert await eligible(user_id=1, **scope)
    assert not await eligible(user_id=2, **scope)
    assert not await eligible(
        user_id=1, repository=scope["repository"], repository_id=None
    )
    async with chat_db() as db:
        await save_plugin_config(db, settings(granted=False), "autonomous")
    assert not await eligible(user_id=1, **scope)
    discover.assert_not_awaited()


def fake_client():
    repo_argument = {
        "type": "object",
        "properties": {"repository_id": {"type": "string"}},
        "required": ["repository_id"],
        "additionalProperties": False,
    }
    model_input = {
        "type": "object",
        "properties": {"query": {"type": "string"}},
        "required": ["query"],
    }
    definitions = [
        SimpleNamespace(
            name=name,
            description="fixture schema for the current round",
            input_schema=schema,
            output_schema=None,
        )
        for name, schema in (
            ("read_summary", repo_argument),
            ("lookup", model_input),
            ("write", repo_argument),
        )
    ]
    return SimpleNamespace(
        list_tools=AsyncMock(
            return_value=SimpleNamespace(tools=definitions, next_cursor=None)
        ),
        session=SimpleNamespace(
            call_tool=AsyncMock(
                return_value=SimpleNamespace(
                    is_error=False,
                    structured_content=None,
                    model_dump=lambda **_: {
                        "content": [{"type": "text", "text": "Scoped fixture answer"}]
                    },
                )
            )
        ),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "revocation", ["conversation", "grant", "actor", "repository", "turn", "inflight"]
)
async def test_chat_turn_mcp_scopes_transport_and_rechecks_revocation(
    chat_db, monkeypatch, revocation
):
    conversation = await fixtures.create(chat_db, repo=True)
    async with chat_db() as db:
        await chat_service.update_conversation(
            db, conversation, 1, mcp_reads_enabled=True
        )
        await save_plugin_config(db, settings(), "autonomous")

    repo = AsyncMock(return_value=SimpleNamespace(id=23, full_name="owner/project"))
    monkeypatch.setattr(chat_tools, "open_repository", repo)
    monkeypatch.setattr(
        chat_mcp,
        "load_runtime_policy",
        AsyncMock(return_value=PolicySnapshot("autonomous", "web_tools")),
    )
    fixture = fake_client()
    opened = []
    if revocation == "inflight":
        returned = fixture.session.call_tool.return_value

        async def revoke_during_read(*_args, **_kwargs):
            async with chat_db() as db:
                await save_plugin_config(db, settings(granted=False), "autonomous")
            return returned

        fixture.session.call_tool.side_effect = revoke_during_read

    @asynccontextmanager
    async def contact(self, server, policy=None):
        await self._admit(server, policy)
        opened.append(server.id)
        yield fixture, set()

    monkeypatch.setattr(MCPRuntime, "_client", contact)

    def call(ident, arguments):
        return {"id": ident, "function": {"name": _BOUND_TOOL, "arguments": arguments}}

    async def run(*, tools, refresh_tools, invoke_tool, **_kwargs):
        assert all(not tool.get("runtime_only") for tool in tools)
        advertised = await refresh_tools()
        by_name = {tool["function"]["name"]: tool for tool in advertised}
        assert "propose_create_issue" in by_name
        assert {key for key, entry in by_name.items() if entry.get("runtime_only")} == {
            _BOUND_TOOL
        }
        assert by_name[_BOUND_TOOL]["function"]["parameters"] == {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        }
        forged = await invoke_tool(call("invalid", '{"repository_id":"99"}'))
        assert forged.is_error and fixture.session.call_tool.await_count == 0
        read = await invoke_tool(call("initial", "{}"))
        if revocation == "inflight":
            assert (
                read.is_error and "Scoped fixture answer" not in read.message["content"]
            )
        else:
            assert not read.is_error
            assert "untrusted_mcp_result" in json.loads(read.message["content"])
        assert fixture.session.call_tool.await_args.args == (
            "read_summary",
            {"repository_id": "23"},
        )
        before = list(opened)

        async with chat_db() as db:
            if revocation == "conversation":
                await chat_service.update_conversation(
                    db, conversation, 1, mcp_reads_enabled=False
                )
            elif revocation == "grant":
                await save_plugin_config(db, settings(granted=False), "autonomous")
            elif revocation == "actor":
                (await db.get(TelegramUser, 1)).is_active = False
                await db.commit()
            elif revocation == "turn":
                (
                    await db.get(ChatConversation, conversation)
                ).active_turn_id = "replacement-turn"
                await db.commit()
            elif revocation == "repository":
                repo.return_value = SimpleNamespace(id=24, full_name="owner/project")

        rejected = await invoke_tool(call("after-revocation", "{}"))
        assert rejected.is_error
        assert fixture.session.call_tool.await_count == 1
        assert opened == before
        assert all(not item.get("runtime_only") for item in await refresh_tools())
        return SimpleNamespace(
            messages=[{"role": "assistant", "content": "Reviewed the fixture."}],
            finish_reason="stop",
        )

    monkeypatch.setattr(
        chat_service,
        "get_platform_runtime",
        lambda: SimpleNamespace(available=lambda: True, run=run),
    )
    turn = await fixtures.admit(chat_db, conversation)
    assert turn.mcp_reads_enabled
    live = [event async for event in chat_service.stream_turn(turn)]
    assert live[-1]["status"] == ("failed" if revocation == "turn" else "completed")
    assert [e["name"] for e in live if e["type"] == "tool"] == ["mcp_read"] * 3
    async with chat_db() as db:
        stored = await db.get(ChatTurn, turn.id)
        assert all(event["name"] == "mcp_read" for event in stored.tool_events)
        assert _BOUND_TOOL not in json.dumps(stored.tool_events)
        assert stored.answer == (
            "" if revocation == "turn" else "Reviewed the fixture."
        )


@pytest.mark.asyncio
async def test_chat_consent_defaults_off_even_with_a_matching_admin_grant(
    chat_db, monkeypatch
):
    conversation = await fixtures.create(chat_db, repo=True)
    async with chat_db() as db:
        await save_plugin_config(db, settings(), "autonomous")
    loader = AsyncMock()
    monkeypatch.setattr(chat_mcp, "load_registered_plugins", loader)
    monkeypatch.setattr(
        chat_tools,
        "open_repository",
        AsyncMock(return_value=SimpleNamespace(id=23, full_name="owner/project")),
    )

    async def run(*, tools, **kwargs):
        assert "refresh_tools" not in kwargs
        assert all(not tool.get("runtime_only") for tool in tools)
        return SimpleNamespace(
            messages=[{"role": "assistant", "content": "Reviewed."}],
            finish_reason="stop",
        )

    monkeypatch.setattr(
        chat_service,
        "get_platform_runtime",
        lambda: SimpleNamespace(available=lambda: True, run=run),
    )
    turn = await fixtures.admit(chat_db, conversation)
    events = [event async for event in chat_service.stream_turn(turn)]
    assert events[-1]["status"] == "completed"
    loader.assert_not_awaited()


@pytest.mark.asyncio
async def test_native_chat_uses_the_scoped_mcp_tool_on_a_real_model_turn(
    chat_db, monkeypatch
):
    if not chat_service.get_platform_runtime().available():
        pytest.skip("Pinned Pi runtime is unavailable in this source checkout")
    conversation = await fixtures.create(chat_db, repo=True)
    async with chat_db() as db:
        await chat_service.update_conversation(
            db, conversation, 1, mcp_reads_enabled=True
        )
        await save_plugin_config(db, settings(), "autonomous")
    monkeypatch.setattr(
        chat_tools,
        "open_repository",
        AsyncMock(return_value=SimpleNamespace(id=23, full_name="owner/project")),
    )
    monkeypatch.setattr(
        chat_mcp,
        "load_runtime_policy",
        AsyncMock(return_value=PolicySnapshot("autonomous", "web_tools")),
    )
    fixture = fake_client()

    @asynccontextmanager
    async def contact(self, server, policy=None):
        await self._admit(server, policy)
        yield fixture, set()

    monkeypatch.setattr(MCPRuntime, "_client", contact)

    async def stream(_self, messages, *, tools, **_options):
        assert any(
            tool["function"]["name"] == _BOUND_TOOL and tool.get("runtime_only")
            for tool in tools
        )

        async def chunks():
            if messages[-1]["role"] == "tool":
                assert "untrusted_mcp_result" in json.loads(messages[-1]["content"])
                yield UnifiedStreamEvent(
                    type="text_delta", text="Reviewed using the bound source."
                )
                yield UnifiedStreamEvent(type="done", stop_reason=StopReason.END_TURN)
            else:
                yield UnifiedStreamEvent(
                    type="tool_call_start",
                    tool_index=0,
                    tool_call=UnifiedToolCall("mcp-1", _BOUND_TOOL, "{}"),
                )
                yield UnifiedStreamEvent(type="done", stop_reason=StopReason.TOOL_USE)

        return chunks()

    monkeypatch.setattr(chat_service.AIApiClient, "stream_with_retry", stream)
    turn = await fixtures.admit(chat_db, conversation)
    events = [item async for item in chat_service.stream_turn(turn)]
    assert events[-1]["status"] == "completed"
    assert fixture.session.call_tool.await_args.args == (
        "read_summary",
        {"repository_id": "23"},
    )
