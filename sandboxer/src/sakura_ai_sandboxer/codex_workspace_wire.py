"""Wire contract for the pinned Codex workspace Responses stream."""

from __future__ import annotations

import re
from pathlib import PurePosixPath
from uuid import NAMESPACE_URL, uuid5

from .codex_approvals import CodexApprovalMode
from .codex_tool_policy import (
    ToolWireRejected,
    canonical,
    is_native_declaration,
    tool_arguments,
)

WORKSPACE_TOOLS = frozenset({"exec_command", "write_stdin", "apply_patch"})
MANAGED_WORKSPACE_TOOLS = frozenset({"apply_patch"})
TOOL_INPUT = {"function_call": "arguments", "custom_tool_call": "input"}
_TOOL_OUTPUT = {
    "function_call_output": "function_call",
    "custom_tool_call_output": "custom_tool_call",
}
_ID = re.compile(r"[A-Za-z0-9_.-]{1,128}")
_PAYLOAD_BYTES = 1024 * 1024
_PATCH_PATH = re.compile(
    r"^\*\*\* (?:(?:Add|Delete|Update) File|Move to): (.+)$", re.MULTILINE
)
_NATIVE_FIELDS = {
    "model",
    "input",
    "instructions",
    "store",
    "stream",
    "tools",
    "tool_choice",
    "parallel_tool_calls",
    "reasoning",
    "text",
    "include",
    "prompt_cache_key",
    "client_metadata",
}
_REVIEWER_FORMAT = {
    "type": "json_schema",
    "strict": False,
    "schema": {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "risk_level": {
                "type": "string",
                "enum": ["low", "medium", "high", "critical"],
            },
            "user_authorization": {
                "type": "string",
                "enum": ["unknown", "low", "medium", "high"],
            },
            "outcome": {"type": "string", "enum": ["allow", "deny"]},
            "rationale": {"type": "string"},
        },
        "required": ["outcome"],
    },
    "name": "codex_output_schema",
}


def codex_workspace_call_id(
    task_id: int, round_number: int, session_id: str, ordinal: int
) -> str:
    """Use a worker-owned sequence, including requests made by the native reviewer."""
    return uuid5(
        NAMESPACE_URL,
        f"sakura:codex:workspace:{task_id}:{round_number}:{session_id}:{ordinal}",
    ).hex


def workspace_model_catalog(
    model_id: str, context_window: int | None, *, isolated_executor: bool = False
) -> bytes:
    """Project the enrolled model onto the admitted Codex workspace tools."""
    model = {
        "slug": model_id,
        "display_name": model_id,
        "supported_in_api": True,
        "visibility": "list",
        "priority": 0,
        "input_modalities": ["text"],
        "shell_type": "unified_exec" if isolated_executor else "disabled",
        "tool_mode": "direct",
        "apply_patch_tool_type": "freeform",
        "model_messages": {
            "instructions_template": (
                "You are the coding agent for an isolated Sakura AI repository task. "
                + (
                    "Use the isolated execution environment for workspace commands. "
                    if isolated_executor
                    else ""
                )
                + "Apply file edits with apply_patch and report the result."
            ),
        },
        "experimental_supported_tools": [],
        "truncation_policy": {"mode": "bytes", "limit": 10_000},
        "supported_reasoning_levels": [],
        "supports_reasoning_summary_parameter": False,
        "support_verbosity": False,
        "include_apps_usage_instructions": False,
    }
    if context_window is not None:
        model["context_window"] = context_window
        model["max_context_window"] = context_window
    return canonical({"models": [model]}).encode()


def _identifier(value: object) -> bool:
    return isinstance(value, str) and _ID.fullmatch(value) is not None


def _text_parts(value: object, kinds: tuple[str, ...]) -> bool:
    return isinstance(value, list) and all(
        isinstance(part, dict)
        and part.get("type") in kinds
        and isinstance(part.get("text"), str)
        and (
            part.keys() == {"type", "text"}
            or (
                part["type"] == "output_text"
                and not part.keys() - {"type", "text", "annotations", "logprobs"}
                and part.get("annotations", []) == []
                and part.get("logprobs", []) == []
            )
        )
        for part in value
    )


def _reasoning_item(item: dict) -> bool:
    return (
        not item.keys()
        - {"type", "status", "id", "summary", "content", "encrypted_content"}
        and _text_parts(item.get("summary", []), ("summary_text",))
        and (
            item.get("content") is None
            or _text_parts(item["content"], ("reasoning_text",))
        )
        and (
            item.get("encrypted_content") is None
            or isinstance(item["encrypted_content"], str)
        )
    )


def _validate_patch(value: object) -> None:
    if not isinstance(value, str) or not value.startswith("*** Begin Patch\n"):
        raise ToolWireRejected("Invalid native workspace patch")
    paths = _PATCH_PATH.findall(value)
    if not paths:
        raise ToolWireRejected("Native workspace patch has no file paths")
    for raw_path in paths:
        path = PurePosixPath(raw_path.strip())
        if (
            "\x00" in raw_path
            or "\\" in raw_path
            or not path.parts
            or ".." in path.parts
            or (path.is_absolute() and not path.is_relative_to("/workspace"))
            or any(part.casefold() in {".git", ".codex"} for part in path.parts)
        ):
            raise ToolWireRejected("Native patch path is outside the editable snapshot")


def validate_workspace_tool_call(
    item: object, names: frozenset[str], *, complete: bool
) -> None:
    if not isinstance(item, dict):
        raise ToolWireRejected("Invalid workspace tool call")
    kind = item.get("type")
    member = TOOL_INPUT.get(kind) if isinstance(kind, str) else None
    name = item.get("name")
    if (
        member is None
        or item.keys() != {"type", "id", "call_id", "name", "status", member}
        or not isinstance(name, str)
        or name not in names
        or (kind == "custom_tool_call") != (name == "apply_patch")
        or not _identifier(item["id"])
        or not _identifier(item["call_id"])
        or item["status"] != ("completed" if complete else "in_progress")
    ):
        raise ToolWireRejected("Invalid workspace tool identity")
    value = item[member]
    if not complete:
        if value != "":
            raise ToolWireRejected("Workspace tool started with unverified input")
    elif kind == "function_call":
        params = tool_arguments(value)
        if name == "exec_command":
            command, workdir = params.get("cmd"), params.get("workdir", "/workspace")
            if (
                not isinstance(command, str)
                or not command.strip()
                or len(command) > 16_384
                or "\x00" in command
                or not isinstance(workdir, str)
                or not workdir
                or len(workdir) > 4096
                or "\\" in workdir
                or "\x00" in workdir
            ):
                raise ToolWireRejected("Invalid native workspace command")
            path = PurePosixPath(workdir)
            if ".." in path.parts or (
                path.is_absolute() and not path.is_relative_to("/workspace")
            ):
                raise ToolWireRejected(
                    "Native command working directory is outside the workspace"
                )
    else:
        _validate_patch(value)


def _normalized_input(value: object, approved_tools: frozenset[str]) -> list[dict]:
    if not isinstance(value, list) or not value:
        raise ToolWireRejected("Workspace Responses input is missing")
    items = []
    pending = {}
    seen = set()
    for item in value:
        if not isinstance(item, dict):
            raise ToolWireRejected("Workspace Responses input is invalid")
        kind = item.get("type")
        identity = item.get("id")
        if identity is not None:
            # Responses gateways can use opaque text item IDs. Tool receipts
            # continue to require the stricter identifiers used by Codex RPC.
            if kind in ("message", "reasoning"):
                valid_id = (
                    isinstance(identity, str)
                    and 0 < len(identity) <= 255
                    and identity.isprintable()
                )
            else:
                valid_id = _identifier(identity)
            if not valid_id:
                raise ToolWireRejected("Workspace Responses input is invalid")
        if kind == "message":
            content = item.get("content")
            if (
                item.keys() - {"id", "type", "role", "content", "phase", "status"}
                or item.get("role") not in ("user", "assistant", "system", "developer")
                or item.get("status") not in (None, "completed")
                or not (
                    isinstance(content, str)
                    or _text_parts(content, ("input_text", "output_text"))
                )
            ):
                raise ToolWireRejected("Workspace message is not plain text")
            message = {
                key: value for key, value in item.items() if key not in {"id", "status"}
            }
            if isinstance(content, list):
                # The native continuation can retain empty output-text metadata.
                message["content"] = [
                    {"type": part["type"], "text": part["text"]} for part in content
                ]
            items.append(message)
            continue
        if kind == "reasoning" and _reasoning_item(item):
            items.append(item)
            continue
        if isinstance(kind, str) and kind in TOOL_INPUT:
            validate_workspace_tool_call(item, approved_tools, complete=True)
            call_id = item["call_id"]
            if call_id in seen:
                raise ToolWireRejected("Workspace tool call is repeated")
            seen.add(call_id)
            pending[call_id] = kind
        elif isinstance(kind, str) and kind in _TOOL_OUTPUT:
            result_id, output = item.get("call_id"), item.get("output")
            if (
                item.keys() - {"id", "type", "call_id", "output"}
                or not _identifier(result_id)
                or pending.get(result_id) != _TOOL_OUTPUT[kind]
                or not (isinstance(output, str) or _text_parts(output, ("input_text",)))
            ):
                raise ToolWireRejected("Workspace tool result has no matching call")
            del pending[result_id]
        else:
            raise ToolWireRejected("Workspace input item is unsupported")
        items.append(item)
    if pending:
        raise ToolWireRejected("Workspace input contains an unfinished tool call")
    return items


def project_workspace_request(
    payload: dict,
    model_id: str,
    mode: CodexApprovalMode,
    allowed_tools: frozenset[str],
) -> dict:
    if not allowed_tools or not allowed_tools <= WORKSPACE_TOOLS:
        raise ToolWireRejected("Workspace tool scope was not enrolled")
    if not isinstance(payload, dict) or (
        payload.keys() - _NATIVE_FIELDS
        or payload.get("model") != model_id
        or payload.get("stream") is not True
        or payload.get("store") is not False
        or payload.get("tool_choice") != "auto"
        or type(payload.get("parallel_tool_calls")) is not bool
        or not isinstance(payload.get("instructions", ""), str)
        or payload.get("include", []) not in ([], ["reasoning.encrypted_content"])
        or len(canonical(payload)) > _PAYLOAD_BYTES
    ):
        raise ToolWireRejected("Workspace request does not match the native envelope")
    tools, text, reasoning = (
        payload.get("tools"),
        payload.get("text", {}),
        payload.get("reasoning", {}),
    )
    if (
        not isinstance(tools, list)
        or not 1 <= len(tools) <= 16
        or not all(map(is_native_declaration, tools))
        or not isinstance(text, dict)
        or text.keys() - {"verbosity", "format"}
        or text.get("verbosity", "medium") not in ("low", "medium", "high")
        or not isinstance(reasoning, dict)
        or reasoning.keys() - {"effort", "summary"}
        or any(
            not isinstance(value, str) or len(value) > 32
            for value in reasoning.values()
        )
    ):
        raise ToolWireRejected("Workspace request fields are not admitted")
    reviewer = "format" in text
    if reviewer and (
        mode != CodexApprovalMode.AUTO
        or canonical(text["format"]) != canonical(_REVIEWER_FORMAT)
    ):
        raise ToolWireRejected("Workspace reviewer format is not admitted")
    admitted = [tool for tool in tools if tool.get("name") in allowed_tools]
    names = frozenset(tool["name"] for tool in admitted)
    if len(names) != len(admitted) or (not reviewer and not names):
        raise ToolWireRejected("Workspace tool declarations do not match")
    projected = {
        key: value
        for key, value in payload.items()
        if key not in {"client_metadata", "prompt_cache_key"}
    }
    projected["tools"] = admitted
    projected["input"] = _normalized_input(payload.get("input"), allowed_tools)
    return projected
