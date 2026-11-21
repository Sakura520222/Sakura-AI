"""Run only inside the isolated, synthetic Claude permission fixture."""

import asyncio
import hashlib
import json
import os
import sys
from pathlib import Path
from uuid import uuid4

_MODEL = "claude-sonnet-4-6"
_SERVER = "sakura_fixture"
_TOOL = f"mcp__{_SERVER}__add"
_TOOL_USE = "toolu_fixture_add"
_INPUT = {"left": 19, "right": 23}
_OUTPUT = "42"
_PROMPT = "Ask the arithmetic fixture to add 19 and 23."
_ANSWERS = {True: "ARITHMETIC_APPROVED", False: "ARITHMETIC_DENIED"}
_COUNTS = [(13, 3), (21, 4)]
_NATIVE_REMINDER_SHA256 = (
    "f52a3b3f506c3f9f3743a96f013c6e76057f16d445b285ed05681388721a641c"
)
_TEXT_BLOCK_FIELDS = {"type", "text", "annotations", "_meta", "cache_control"}


class FixtureFault(RuntimeError):
    """Carry a fixed test stage without emitting request or callback bodies."""


def require(condition, diagnostic):
    if not condition:
        raise FixtureFault(diagnostic)


def _events(leg, allow):
    input_tokens, output_tokens = _COUNTS[leg]
    message = {
        "id": f"msg_fixture_{leg + 1}",
        "type": "message",
        "role": "assistant",
        "model": _MODEL,
        "content": [],
        "stop_reason": None,
        "stop_sequence": None,
        "usage": {
            "input_tokens": input_tokens,
            "output_tokens": 0,
            "cache_creation_input_tokens": 0,
            "cache_read_input_tokens": 0,
        },
    }
    if leg == 0:
        block = {"type": "tool_use", "id": _TOOL_USE, "name": _TOOL, "input": {}}
        delta = {"type": "input_json_delta", "partial_json": json.dumps(_INPUT)}
    else:
        block = {"type": "text", "text": ""}
        delta = {"type": "text_delta", "text": _ANSWERS[allow]}
    yield {"type": "message_start", "message": message}
    yield {"type": "content_block_start", "index": 0, "content_block": block}
    yield {"type": "content_block_delta", "index": 0, "delta": delta}
    yield {"type": "content_block_stop", "index": 0}
    yield {
        "type": "message_delta",
        "delta": {
            "stop_reason": "end_turn" if leg else "tool_use",
            "stop_sequence": None,
        },
        "usage": {"output_tokens": output_tokens},
    }
    yield {"type": "message_stop"}


def _blocks(messages, *, role, kind):
    return [
        part
        for message in messages
        if message.get("role") == role and isinstance(message.get("content"), list)
        for part in message["content"]
        if part.get("type") == kind
    ]


def _tool_result_text(block):
    if (
        isinstance(block, dict)
        and block.get("type") == "text"
        and block.keys() <= _TEXT_BLOCK_FIELDS
        and isinstance(block.get("text"), str)
    ):
        return block["text"]
    return None


def _exact_arithmetic_output(value):
    # Claude can render MCP results as text, text blocks, or JSON encoded in
    # either form. Unwrap one result at each layer, with a fixed depth bound.
    for _ in range(6):
        if type(value) is int:
            return value == int(_OUTPUT)
        if isinstance(value, str):
            text = value.strip()
            if text == _OUTPUT:
                return True
            if len(text) > 2048 or not text.startswith(("[", "{", '"')):
                return False
            try:
                value = json.loads(text, object_pairs_hook=_unique_fields)
            except ValueError, RecursionError:
                return False
        elif isinstance(value, list) and len(value) == 1:
            value = value[0]
        elif isinstance(value, dict):
            if (text := _tool_result_text(value)) is not None:
                value = text
            elif value.keys() <= {"content", "isError"} and "content" in value:
                if value.get("isError", False) is not False:
                    return False
                value = value["content"]
            elif value.keys() in ({"result"}, {"sum"}):
                amount = next(iter(value.values()))
                return type(amount) is int and amount == int(_OUTPUT)
            else:
                return False
        else:
            return False
    return False


def _native_arithmetic_result(content):
    if _exact_arithmetic_output(content):
        return True
    if not isinstance(content, list) or len(content) != 2:
        return False
    output = _tool_result_text(content[0])
    companion = _tool_result_text(content[1])
    if output is None or output.strip() != _OUTPUT or companion is None:
        return False
    # The pinned native CLI attaches one fixed system reminder to this tool's
    # output. Only that companion can accompany the result in this fixture.
    companion = companion.strip()
    return (
        companion.startswith("<system-reminder>")
        and companion.endswith("</system-reminder>")
        and hashlib.sha256(companion.encode()).hexdigest() == _NATIVE_REMINDER_SHA256
    )


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate fixture result key")
    return fields


def _result_shape(value, depth=0):
    if isinstance(value, str):
        text = value.lstrip()
        if text.startswith("{"):
            return "json_object_text"
        if text.startswith("["):
            return "json_array_text"
        return "plain_text"
    if isinstance(value, list):
        if len(value) == 1 and depth < 2:
            return f"one_{_result_shape(value[0], depth + 1)}"
        return "array"
    if isinstance(value, dict):
        if value.get("type") == "text" and depth < 2:
            return f"text_block_{_result_shape(value.get('text'), depth + 1)}"
        if "content" in value and depth < 2:
            return f"envelope_{_result_shape(value['content'], depth + 1)}"
        return "object"
    return "scalar"


class _Scenario:
    def __init__(self, allow, *, ask=True):
        self.allow = allow
        self.ask = ask
        self.approvals = 0
        self.granted = False
        self.host_calls = 0
        self.requests = 0
        self.error = None

    def responses(self, data):
        leg = self.requests
        require(leg in (0, 1), "unexpected_third_messages_request")
        require(
            data.get("model") == _MODEL and data.get("stream") is True, "model_scope"
        )
        require(
            [tool["name"] for tool in data.get("tools", [])] == [_TOOL],
            "provider_tool_scope",
        )
        messages = data["messages"]
        calls = _blocks(messages, role="assistant", kind="tool_use")
        results = _blocks(messages, role="user", kind="tool_result")
        if leg == 0:
            require(not calls and not results, "unexpected_first_leg_tool_history")
        else:
            require(
                len(calls) == len(results) == 1
                and self.approvals == int(self.ask)
                and self.host_calls == int(self.allow),
                "unexpected_tool_history",
            )
            call, result = calls[0], results[0]
            require(
                (call["id"], call["name"], call["input"]) == (_TOOL_USE, _TOOL, _INPUT)
                and result.get("tool_use_id") == _TOOL_USE,
                "continuation_tool_identity",
            )
            require(
                (result.get("is_error", False) is True) != self.allow,
                "continuation_permission_effect",
            )
            if self.allow:
                content = result.get("content")
                require(
                    _native_arithmetic_result(content),
                    f"continuation_arithmetic_result_{_result_shape(content)}",
                )
        self.requests += 1
        return _events(leg, self.allow)

    async def serve(self, reader, writer):
        try:
            async with asyncio.timeout(5):
                head = (await reader.readuntil(b"\r\n\r\n"))[:-4].split(b"\r\n")
                require(
                    head[0]
                    in {
                        b"POST /v1/messages HTTP/1.1",
                        b"POST /v1/messages?beta=true HTTP/1.1",
                    },
                    "unexpected_provider_path",
                )
                lengths = [
                    row.split(b":", 1)[1].strip()
                    for row in head[1:]
                    if row.lower().startswith(b"content-length:")
                ]
                require(
                    len(lengths) == 1
                    and lengths[0].isdigit()
                    and 0 < int(lengths[0]) <= 256 * 1024,
                    "provider_request_length",
                )
                data = json.loads(await reader.readexactly(int(lengths[0])))
                frames = b"".join(
                    b"event: "
                    + event["type"].encode()
                    + b"\ndata: "
                    + json.dumps(event).encode()
                    + b"\n\n"
                    for event in self.responses(data)
                )
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\nContent-Length: "
                    + str(len(frames)).encode()
                    + b"\r\n\r\n"
                    + frames
                )
                await writer.drain()
        except Exception as error:
            if self.error is None:
                self.error = error
            writer.write(
                b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
            )
        finally:
            writer.close()
            await writer.wait_closed()


async def _exercise(allow, *, mode="default"):
    from claude_agent_sdk import (
        AssistantMessage,
        ClaudeAgentOptions,
        ClaudeSDKClient,
        PermissionResultAllow,
        PermissionResultDeny,
        ResultMessage,
        StreamEvent,
        SystemMessage,
        TextBlock,
        create_sdk_mcp_server,
        tool,
    )

    ask = mode == "default"
    case = _Scenario(allow, ask=ask)
    session_id = str(uuid4())
    phase = "initialization"
    usage = []
    terminal = None

    async def permission(name, arguments, context):
        case.approvals += 1
        require(
            ask
            and case.requests == 1
            and case.approvals == 1
            and case.host_calls == 0
            and name == _TOOL
            and arguments == _INPUT
            and context.tool_use_id == _TOOL_USE
            and context.agent_id is None,
            "unexpected_native_permission_request",
        )
        if not allow:
            return PermissionResultDeny(message="The fixture owner refused this call.")
        case.granted = True
        return PermissionResultAllow(updated_input=dict(_INPUT))

    @tool(
        "add",
        "Add the two integers in this isolated fixture.",
        {"left": int, "right": int},
    )
    async def add(arguments):
        case.host_calls += 1
        require(
            case.requests == 1
            and case.host_calls == 1
            and arguments == _INPUT
            and (case.granted if ask else case.approvals == 0),
            "unapproved_host_tool_call",
        )
        case.granted = False
        return {
            "content": [
                {"type": "text", "text": str(arguments["left"] + arguments["right"])}
            ],
        }

    server = await asyncio.start_server(case.serve, "127.0.0.1", 0, limit=65_536)
    async with server:
        port = server.sockets[0].getsockname()[1]
        options = ClaudeAgentOptions(
            cli_path="/fixture/claude",
            cwd="/",
            system_prompt="Call the single bundled fixture tool.",
            model=_MODEL,
            session_id=session_id,
            permission_mode=mode,
            can_use_tool=permission,
            tools=[],
            allowed_tools=[],
            setting_sources=[],
            mcp_servers={_SERVER: create_sdk_mcp_server(_SERVER, tools=[add])},
            settings=json.dumps(
                {
                    "disableAllHooks": True,
                    **({"permissions": {"ask": [_TOOL]}} if ask else {}),
                }
            ),
            extra_args={
                "strict-mcp-config": None,
                "disable-slash-commands": None,
                "no-session-persistence": None,
            },
            include_partial_messages=True,
            thinking={"type": "disabled"},
            verbatim_prompts=True,
            max_turns=3,
            env={
                "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{port}",
                # A local mock marker lets the CLI construct HTTP requests.
                "ANTHROPIC_API_KEY": "synthetic-fixture-only",
                "ENABLE_TOOL_SEARCH": "false",
            },
        )
        try:
            async with asyncio.timeout(25), ClaudeSDKClient(options=options) as client:
                info = await client.get_server_info()
                require(
                    isinstance(info, dict)
                    and info.get("current_permission_mode") == mode,
                    "native_permission_mode_unverified",
                )
                phase = "turn"
                await client.query(_PROMPT, session_id=session_id)
                init_seen = False
                answer = []
                async for message in client.receive_response():
                    if isinstance(message, SystemMessage) and message.subtype == "init":
                        require(
                            not init_seen
                            and message.data.get("session_id") == session_id
                            and message.data.get("permissionMode") == mode
                            and message.data.get("claude_code_version") == "2.1.328"
                            and message.data.get("tools") == [_TOOL],
                            "native_init_scope",
                        )
                        init_seen = True
                    elif isinstance(message, AssistantMessage):
                        answer.extend(
                            part.text
                            for part in message.content
                            if isinstance(part, TextBlock)
                        )
                    elif isinstance(message, StreamEvent):
                        require(
                            message.session_id == session_id, "native_stream_session"
                        )
                        if message.event["type"] == "message_start":
                            usage.append(
                                [message.event["message"]["usage"]["input_tokens"]]
                            )
                        elif message.event["type"] == "message_delta":
                            usage[-1].append(message.event["usage"]["output_tokens"])
                    elif isinstance(message, ResultMessage):
                        terminal = message
        except Exception as failure:
            if isinstance(case.error, FixtureFault):
                raise case.error from None
            if isinstance(failure, FixtureFault):
                raise
            raise FixtureFault(f"native_{phase}_{type(failure).__name__}") from None
    if isinstance(case.error, FixtureFault):
        raise case.error from None
    require(case.error is None, "local_provider_error")
    require(
        init_seen
        and terminal is not None
        and terminal.session_id == session_id
        and terminal.subtype == "success"
        and terminal.is_error is False
        and "".join(answer) == _ANSWERS[allow],
        "native_turn_completion",
    )
    require(
        [tuple(pair) for pair in usage] == _COUNTS,
        "native_per_request_usage",
    )
    require(
        (case.approvals, case.host_calls, case.requests) == (int(ask), int(allow), 2),
        "unexpected_permission_counts",
    )
    return {
        "approval_callbacks": case.approvals,
        "host_calls": case.host_calls,
        "messages_requests": case.requests,
        "synthetic_usage": usage,
    }


async def _main():
    sys.path.insert(0, "/fixture/sdk.whl")
    os.environ.clear()
    os.environ.update(
        HOME="/tmp/claude-fixture-home",
        XDG_CONFIG_HOME="/tmp/claude-fixture-home/.config",
        XDG_CACHE_HOME="/tmp/claude-fixture-home/.cache",
        PATH="/opt/venv/bin:/usr/local/bin:/usr/bin:/bin",
        DISABLE_AUTOUPDATER="1",
        CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
    )
    Path(os.environ["HOME"]).mkdir(mode=0o700, exist_ok=False)
    from claude_agent_sdk import __version__

    require(__version__ == "0.2.185", "native_sdk_version")
    print(
        json.dumps(
            {
                "approved": await _exercise(True),
                "denied": await _exercise(False),
                "bypass": await _exercise(True, mode="bypassPermissions"),
            }
        )
    )


if __name__ == "__main__":
    try:
        asyncio.run(_main())
    except FixtureFault as failure:
        print(json.dumps({"stage": str(failure)}))
        sys.exit(1)
    except Exception as failure:
        print(json.dumps({"stage": type(failure).__name__}))
        sys.exit(1)
