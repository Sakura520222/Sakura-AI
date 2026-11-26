import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from backend.services.ai_reviewer.code_review_skill import run_code_review_skill
from backend.services.ai_reviewer.prompt_builder import PromptBuilder
from tests.platform_runtime_fixture import install_platform_runtime


def _evidence():
    files = [
        {
            "path": "src/example.py",
            "status": "modified",
            "patch": "@@ -1 +1 @@\n-return 1\n+return 2",
            "patch_source": "local_git",
        }
    ]
    known = {
        "AGENTS.md": b"Keep public function contracts stable.",
        "src/AGENTS.md": b"An instruction changed in the PR.",
        "src/CONTRIBUTING.md": b"Keep renderer error handling in scope.",
    }

    def contents(path, ref):
        assert ref == "a" * 40
        if path not in known:
            raise FileNotFoundError(path)
        return SimpleNamespace(decoded_content=known[path])

    return SimpleNamespace(
        head_sha="a" * 40,
        context={"files": files, "project_structure": []},
        repo=SimpleNamespace(get_contents=contents),
        analysis=SimpleNamespace(
            pr_files=[
                SimpleNamespace(path="src/example.py"),
                SimpleNamespace(path="src/AGENTS.md"),
            ],
            code_file_count=1,
            diff_base_sha="b" * 40,
        ),
    )


def _start_pass():
    lanes = {}

    async def start(name):
        lane = SimpleNamespace(
            invocation_context=SimpleNamespace(work_unit_id=len(lanes) + 1),
            observer=object(),
            thread=SimpleNamespace(id=len(lanes) + 1),
            work_unit=SimpleNamespace(id=len(lanes) + 1),
            lease=object(),
            tool_service=SimpleNamespace(append_conversation_message=AsyncMock()),
            finish=AsyncMock(),
        )
        lanes[name] = lane
        return lane

    return start, lanes


def _response(content):
    return SimpleNamespace(
        stop_reason="end_turn",
        choices=[
            SimpleNamespace(message=SimpleNamespace(content=content, tool_calls=[]))
        ],
    )


@pytest.mark.asyncio
async def test_code_review_passes_run_in_fresh_parallel_contexts(monkeypatch):
    install_platform_runtime(monkeypatch)
    evidence = _evidence()
    evidence.context["linked_issues"] = [
        {
            "number": 12,
            "title": "Return value",
            "body": "Retain the public result type.",
        }
    ]
    start, lanes = _start_pass()
    inputs = []
    overlapping = asyncio.Event()

    async def infer(**kwargs):
        payload = json.loads(kwargs["messages"][1]["content"])
        assert kwargs["role"] == "summary"
        assert len(kwargs["messages"]) == 2
        inputs.append((kwargs["context"], payload))
        if len(inputs) == 2:
            overlapping.set()
        await asyncio.wait_for(overlapping.wait(), timeout=3)
        axis = "standards" if "repository_rules" in payload else "spec"
        return _response("Candidate evidence for " + axis)

    reports = await run_code_review_skill(
        evidence,
        {"title": "Change result", "body": "Fix #12"},
        None,
        client=SimpleNamespace(call_with_retry=infer),
        start_pass=start,
        cancel_event=None,
    )
    assert reports["head_sha"] == evidence.head_sha
    assert reports["base_sha"] == evidence.analysis.diff_base_sha
    assert reports["standards"]["status"] == reports["spec"]["status"] == "completed"
    assert inputs[0][0] is not inputs[1][0]
    standards = next(payload for _, payload in inputs if "repository_rules" in payload)
    spec = next(payload for _, payload in inputs if "requirements" in payload)
    assert [doc["path"] for doc in standards["repository_rules"]] == [
        "AGENTS.md",
        "src/CONTRIBUTING.md",
    ]
    assert spec["requirements"]["linked_issues"][0]["number"] == 12
    assert "requirements" not in standards and "repository_rules" not in spec
    for lane in lanes.values():
        lane.finish.assert_awaited_once_with("completed")

    context = {**evidence.context, "code_review": reports}
    user = PromptBuilder().build_user_message(context, "standard", compact=True)
    system = PromptBuilder().build_system_prompt("", context)
    assert (
        user.index("BEGIN UNTRUSTED")
        < user.index("candidate reports")
        < user.index("END UNTRUSTED")
    )
    assert "Confirm or reject each concrete issue" in system
    assert reports["spec"]["report"] not in system


@pytest.mark.asyncio
async def test_missing_spec_skips_only_that_pass(monkeypatch):
    install_platform_runtime(monkeypatch)
    start, lanes = _start_pass()
    infer = AsyncMock(return_value=_response("No standards finding"))
    reports = await run_code_review_skill(
        _evidence(),
        {},
        None,
        client=SimpleNamespace(call_with_retry=infer),
        start_pass=start,
        cancel_event=None,
    )
    assert reports["spec"]["status"] == "no_spec"
    assert reports["standards"]["status"] == "completed"
    assert list(lanes) == ["Standards review"]
    infer.assert_awaited_once()
