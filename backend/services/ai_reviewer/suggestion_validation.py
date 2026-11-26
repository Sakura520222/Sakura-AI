"""Validate the exact replacement that GitHub would apply to the PR head."""

import json
import re
from pathlib import PurePosixPath

import yaml

_SUGGESTION_FENCE = re.compile(r"((?:\x60{3,}|~{3,})[ \t]*)suggestion\b", re.IGNORECASE)
_REPLACEMENT = re.compile(
    r"^\x60{3}suggestion\n(.*?)\n\x60{3}[ \t]*\s*\Z",
    re.MULTILINE | re.DOTALL,
)


def demote_suggestion_fences(body: str) -> str:
    """Keep suggested code visible without making it an executable GitHub edit."""
    return _SUGGESTION_FENCE.sub(r"\g<1>text", body)


def _reject_json_constant(_: str) -> None:
    raise ValueError("Non-standard JSON constant")


def suggestion_preserves_syntax(
    body: str, path: str, source: str, start: int, end: int
) -> bool:
    """Apply one unambiguous suggestion in memory and parse the entire file."""
    body = body.replace("\r\n", "\n")
    match = _REPLACEMENT.search(body)
    if match is None or len(_SUGGESTION_FENCE.findall(body)) != 1:
        return False
    code = match.group(1)
    replacement = code.split("\n")
    if not code.strip() or any(
        line.lstrip().startswith(("\x60\x60\x60", "~~~")) for line in replacement
    ):
        return False

    source = source.replace("\r\n", "\n")
    if "\r" in source or "\r" in code:
        return False
    lines = source.split("\n")
    line_count = len(lines) - int(source.endswith("\n"))
    if not 1 <= start <= end <= line_count:
        return False
    updated = "\n".join([*lines[: start - 1], *replacement, *lines[end:]])

    try:
        match PurePosixPath(path).suffix.lower():
            case ".py" | ".pyi":
                compile(updated, "<PR suggestion>", "exec", dont_inherit=True)
            case ".json":
                json.loads(updated, parse_constant=_reject_json_constant)
            case ".yaml" | ".yml":
                for _ in yaml.parse(updated, Loader=yaml.SafeLoader):
                    pass
            case _:
                return False
    except SyntaxError, ValueError, RecursionError, yaml.YAMLError:
        return False
    return True
