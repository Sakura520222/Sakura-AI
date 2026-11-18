import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from backend.services.ai_reviewer import approval_rebuttal


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("decision", "examined", "expected"),
    [
        ("clear", ["release.yml", "setup.py"], "clear"),
        ("concern", ["release.yml", "setup.py"], "concern"),
        ("clear", ["setup.py"], "insufficient"),
        ("clear", ["release.yml", "setup.py", "setup.py"], "insufficient"),
        ("approve", ["release.yml", "setup.py"], "insufficient"),
    ],
)
async def test_approval_requires_the_complete_independent_evidence(
    monkeypatch, decision, examined, expected
):
    payload = json.dumps({"verdict": decision, "examined_files": examined})
    call = AsyncMock(return_value=SimpleNamespace(content=payload))
    monkeypatch.setattr(approval_rebuttal.AIApiClient, "call_with_retry", call)

    async def run(*, messages, tools, invoke_model, **kwargs):
        assert not tools
        assert kwargs["max_turns"] == 1
        reply = await invoke_model(messages, tools)
        return SimpleNamespace(finish_reason="stop", messages=[reply])

    monkeypatch.setattr(
        approval_rebuttal,
        "get_platform_runtime",
        lambda: SimpleNamespace(available=lambda: True, run=run),
    )
    files = [
        {
            "path": "release.yml",
            "patch": "@@ -1 +1 @@\n- include: [manifest, dist]\n+ include: [dist]",
        },
        {
            "path": "setup.py",
            "patch": "@@ -1 +1 @@\n- read_manifest()\n+ read_manifest(required=True)",
        },
    ]
    assert (
        await approval_rebuttal.corroborate_approval(files, "f" * 40, remaining=10)
        == expected
    )
    sent = json.loads(call.await_args.args[0][1]["content"])
    assert sent["head_sha"] == "f" * 40
    assert sent["files"] == files


@pytest.mark.asyncio
async def test_excess_evidence_falls_back_without_partial_model_request(monkeypatch):
    run = AsyncMock()
    monkeypatch.setattr(
        approval_rebuttal,
        "get_platform_runtime",
        lambda: SimpleNamespace(available=lambda: True, run=run),
    )
    result = await approval_rebuttal.corroborate_approval(
        [{"path": "large.txt", "patch": "x" * 100_000}], "a" * 40, remaining=10
    )
    assert result == "insufficient"
    run.assert_not_awaited()
