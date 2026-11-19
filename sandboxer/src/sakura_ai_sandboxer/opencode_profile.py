"""Configuration shared by the OpenCode ACP adapter and its isolated launcher."""

import re
from dataclasses import dataclass
from uuid import NAMESPACE_URL, uuid5

OPENCODE_PROTOCOL = 1
OPENCODE_RELAY_MODEL = "sakura/selected"
OPENCODE_RELAY_PORT = 7445
OPENCODE_TEXT_MODE = "sakura-text"
OPENCODE_SESSION_ID = re.compile(r"ses_[A-Za-z0-9_-]{1,124}")
OPENCODE_EMPTY_OR_SLASH_PROMPT = re.compile(r"^[\s\ufeff]*(?:/|$)")


def provider_call_id(task_id: int, execution_round: int, request_id: str) -> str:
    return uuid5(
        NAMESPACE_URL,
        f"sakura:opencode:provider:{task_id}:{execution_round}:{request_id}",
    ).hex


def chat_provider_call_id(conversation_id: str, turn_id: str, request_id: str) -> str:
    return uuid5(
        NAMESPACE_URL,
        f"sakura:opencode:chat-provider:{conversation_id}:{turn_id}:{request_id}",
    ).hex


@dataclass(frozen=True, slots=True)
class OpenCodeProviderRelay:
    port: int
    context_tokens: int
    output_tokens: int

    def __post_init__(self) -> None:
        if (
            type(self.port) is not int
            or not 1 <= self.port <= 65535
            or type(self.context_tokens) is not int
            or type(self.output_tokens) is not int
            or not 0 < self.output_tokens <= self.context_tokens
        ):
            raise ValueError("Invalid OpenCode provider relay")


def text_profile(model: str, relay: OpenCodeProviderRelay | None = None) -> dict:
    config = {
        "model": model,
        "small_model": model,
        "enabled_providers": [model.split("/", 1)[0]],
        "default_agent": OPENCODE_TEXT_MODE,
        "agent": {
            OPENCODE_TEXT_MODE: {"mode": "primary", "permission": {"*": "deny"}},
            "title": {"disable": True},
            "summary": {"disable": True},
        },
        "permission": {"*": "deny"},
        "share": "disabled",
        "snapshot": False,
        "plugin": [],
        "mcp": {},
    }
    if relay is not None:
        if model != OPENCODE_RELAY_MODEL:
            raise ValueError("OpenCode relay requires the local model alias")
        config["provider"] = {
            "sakura": {
                "name": "Sakura AI",
                "npm": "@ai-sdk/openai-compatible",
                "options": {
                    "apiKey": "sakura-loopback",
                    "baseURL": f"http://127.0.0.1:{relay.port}/v1",
                    "timeout": False,
                    "headerTimeout": False,
                    "chunkTimeout": False,
                },
                "models": {
                    "selected": {
                        "name": "Selected model",
                        "limit": {
                            "context": relay.context_tokens,
                            "output": relay.output_tokens,
                        },
                        "tool_call": False,
                        "attachment": False,
                        "reasoning": False,
                    },
                },
            }
        }
    return config
