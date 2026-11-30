"""Handle the pinned Claude SDK permission and MCP control requests."""

from collections.abc import Awaitable, Callable
from re import compile as compile_pattern
from typing import Literal

from backend.services.claude_messages_relay import (
    CLAUDE_TOOL_DENIAL,
    ClaudeMessagesRejected,
    ClaudeMessagesRelay,
    ClaudeToolInvocation,
    ClaudeToolResult,
)

SERVER_NAME = "sakura_workspace"
_PREFIX = f"mcp__{SERVER_NAME}__"
_CONTROL_ID = compile_pattern(r"[A-Za-z0-9_.-]{1,128}")
_MCP_VERSIONS = {"2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"}
ClaudeToolMode = Literal["default", "bypassPermissions"]


async def _allow_pinned_native_call(_invocation: ClaudeToolInvocation) -> bool:
    return True


class ClaudeToolControl:
    """Bind native requests to a single App-owned workspace tool inventory."""

    def __init__(
        self,
        relay: ClaudeMessagesRelay,
        *,
        mode: ClaudeToolMode,
        execute: Callable[[ClaudeToolInvocation], Awaitable[ClaudeToolResult]],
        decide: Callable[[ClaudeToolInvocation], Awaitable[bool]] | None = None,
    ):
        tools = relay.tools
        if (
            mode not in ("default", "bypassPermissions")
            or (mode == "default") != (decide is not None)
            or not tools
            or any(not tool.name.startswith(_PREFIX) for tool in tools)
        ):
            raise ClaudeMessagesRejected("Claude workspace control scope is invalid")
        self.mode = mode
        self._relay = relay
        self._decide = decide
        self._execute = execute
        self._tools = {tool.name.removeprefix(_PREFIX): tool for tool in tools}
        self._effects: set[str] = set()
        self._mcp_version: str | None = None
        self._initialized = False
        self._listed = False

    def settings(self) -> dict:
        settings = {"disableAllHooks": True}
        if self.mode == "default":
            settings["permissions"] = {
                "ask": [tool.name for tool in self._tools.values()]
            }
        return settings

    async def reply(self, frame: dict) -> dict:
        if (
            not isinstance(frame, dict)
            or frame.get("type") != "control_request"
            or not isinstance(request_id := frame.get("request_id"), str)
            or not _CONTROL_ID.fullmatch(request_id)
            or not isinstance(request := frame.get("request"), dict)
        ):
            raise ClaudeMessagesRejected("Invalid Claude SDK control request")
        subtype = request.get("subtype")
        if subtype == "can_use_tool":
            response = await self._permission(request_id, request)
        elif subtype == "mcp_message" and request.get("server_name") == SERVER_NAME:
            response = {"mcp_response": await self._mcp(request_id, request.get("message"))}
        else:
            raise ClaudeMessagesRejected("Claude SDK control request is outside its scope")
        return {
            "type": "control_response",
            "response": {
                "subtype": "success",
                "request_id": request_id,
                "response": response,
            },
        }

    def _claim_effect(self, request_id: str) -> None:
        if request_id in self._effects:
            raise ClaudeMessagesRejected("Claude SDK effect request was already used")
        self._effects.add(request_id)

    async def _permission(self, request_id: str, request: dict) -> dict:
        if (
            self._decide is None
            or not self._listed
            or request.get("agent_id") is not None
            or not isinstance(identifier := request.get("tool_use_id"), str)
            or not isinstance(name := request.get("tool_name"), str)
            or not isinstance(arguments := request.get("input"), dict)
        ):
            raise ClaudeMessagesRejected("Claude SDK permission request is outside its scope")
        self._claim_effect(request_id)
        if await self._relay.authorize_tool(
            ClaudeToolInvocation(identifier, name, arguments), self._decide
        ):
            return {"behavior": "allow", "updatedInput": arguments}
        return {"behavior": "deny", "message": CLAUDE_TOOL_DENIAL}

    async def _mcp(self, request_id: str, message: object) -> dict:
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            raise ClaudeMessagesRejected("Invalid Claude SDK MCP request")
        method = message.get("method")
        params = message.get("params", {})
        if not isinstance(params, dict):
            raise ClaudeMessagesRejected("Invalid Claude SDK MCP parameters")
        if (
            method == "notifications/initialized"
            and "id" not in message
            and self._mcp_version is not None
            and not self._initialized
        ):
            self._initialized = True
            return {"jsonrpc": "2.0", "result": {}}
        identifier = message.get("id")
        if not (
            type(identifier) is int and 0 <= identifier <= 2**53 - 1
            or isinstance(identifier, str) and _CONTROL_ID.fullmatch(identifier)
        ):
            raise ClaudeMessagesRejected("Invalid Claude SDK MCP identity")
        if method == "initialize" and self._mcp_version is None:
            version = params.get("protocolVersion")
            if not isinstance(version, str) or version not in _MCP_VERSIONS:
                raise ClaudeMessagesRejected("Unsupported Claude SDK MCP version")
            self._mcp_version = version
            result = {
                "protocolVersion": version,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": SERVER_NAME, "version": "1.0.0"},
            }
        elif method == "tools/list" and self._initialized and not params.get("cursor"):
            self._listed = True
            result = {
                "tools": [
                    {"name": name, "description": tool.description, "inputSchema": tool.input_schema}
                    for name, tool in self._tools.items()
                ]
            }
        elif method == "tools/call" and self._listed:
            name, arguments = params.get("name"), params.get("arguments")
            if (
                not isinstance(name, str)
                or name not in self._tools
                or not isinstance(arguments, dict)
            ):
                raise ClaudeMessagesRejected("Claude SDK MCP tool is outside its scope")
            call = self._relay.resolve_native_tool(self._tools[name].name, arguments)
            self._claim_effect(request_id)
            if self.mode == "bypassPermissions":
                await self._relay.authorize_tool(call, _allow_pinned_native_call)
            effect = await self._relay.execute_tool(call, self._execute)
            result = {
                "content": [{"type": "text", "text": effect.content}],
                "isError": effect.is_error,
            }
        else:
            raise ClaudeMessagesRejected("Claude SDK MCP request is outside its scope")
        return {"jsonrpc": "2.0", "id": identifier, "result": result}
