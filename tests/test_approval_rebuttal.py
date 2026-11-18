import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from backend.core.ai_protocol.errors import ReviewCancelledError
from backend.core.github_app import GitHubAppClient
from backend.services.ai_reviewer import approval_rebuttal
from backend.workers import review_worker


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
    cancel_event = asyncio.Event()

    async def run(*, messages, tools, invoke_model, **kwargs):
        assert not tools
        assert kwargs["max_turns"] == 1
        assert kwargs["cancel_event"] is cancel_event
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
        await approval_rebuttal.corroborate_approval(
            files, "f" * 40, cancel_event=cancel_event
        )
        == expected
    )
    assert call.await_args.kwargs["cancel_event"] is cancel_event
    assert "timeout" not in call.await_args.kwargs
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
        [{"path": "large.txt", "patch": "x" * 100_000}], "a" * 40
    )
    assert result == "insufficient"
    run.assert_not_awaited()


@pytest.mark.asyncio
async def test_approval_cancellation_reaches_the_review_worker(monkeypatch):
    monkeypatch.setattr(
        review_worker,
        "get_decision_engine",
        lambda: SimpleNamespace(
            make_decision=lambda **_: (review_worker.ReviewDecision.APPROVE, "")
        ),
    )
    cancel_event = asyncio.Event()

    async def cancelled_run(**kwargs):
        kwargs["cancel_event"].set()
        raise ReviewCancelledError()

    monkeypatch.setattr(
        approval_rebuttal,
        "get_platform_runtime",
        lambda: SimpleNamespace(available=lambda: True, run=cancelled_run),
    )
    head_sha = "a" * 40
    with pytest.raises(ReviewCancelledError):
        await review_worker.ReviewWorker._make_and_submit_decision(
            None,
            {"repo_full_name": "owner/repo", "head_sha": head_sha},
            {"approval_evidence": {"head_sha": head_sha}},
            1,
            "review",
            None,
            None,
            approval_files=[{"path": "README.md", "patch": "+Read me"}],
            cancel_event=cancel_event,
        )
    assert cancel_event.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize("head_changed", [False, True])
async def test_approval_body_fallback_keeps_the_reviewed_commit(
    monkeypatch, head_changed
):
    monkeypatch.setattr(
        approval_rebuttal, "corroborate_approval", AsyncMock(return_value="clear")
    )
    monkeypatch.setattr(
        review_worker,
        "get_decision_engine",
        lambda: SimpleNamespace(
            make_decision=lambda **_: (review_worker.ReviewDecision.APPROVE, ""),
            format_review_body=lambda **_: "Review",
            _get_repo_policy=lambda _: {},
        ),
    )
    monkeypatch.setattr(
        review_worker,
        "get_strategy_config",
        lambda: SimpleNamespace(get_strategy=lambda _: {}),
    )
    monkeypatch.setattr(
        review_worker, "settings", SimpleNamespace(enable_inline_comments=True)
    )
    head_sha = "a" * 40
    admitted = object()
    bodies = []

    def create_review(*, event, body, comments, commit):
        assert event == "APPROVE"
        assert commit is admitted
        if comments:
            raise RuntimeError("Inline submission failed")
        bodies.append(body)
        return SimpleNamespace(id=1)

    def pull(sha):
        return SimpleNamespace(
            head=SimpleNamespace(sha=sha), create_review=create_review
        )

    repo = SimpleNamespace(
        get_pull=Mock(
            side_effect=[
                pull(head_sha),
                pull(head_sha),
                pull("b" * 40 if head_changed else head_sha),
            ]
        ),
        get_commit=Mock(return_value=admitted),
    )
    github_app = object.__new__(GitHubAppClient)
    github_app.get_repo_client = lambda *_: SimpleNamespace(get_repo=lambda _: repo)
    github_app.get_bot_username = lambda *_: None
    worker = SimpleNamespace(github_app=github_app, _log_activity=AsyncMock())

    _, _, result = await review_worker.ReviewWorker._make_and_submit_decision(
        worker,
        {
            "repo_owner": "owner",
            "repo_name": "repo",
            "repo_full_name": "owner/repo",
            "pr_number": 7,
            "head_sha": head_sha,
        },
        {
            "approval_evidence": {"head_sha": head_sha},
            "inline_comments": [
                {"file_path": "README.md", "line_number": 1, "body": "Note"}
            ],
        },
        1,
        "review",
        None,
        SimpleNamespace(strategy="default", is_incremental=False),
        output_language="en",
    )

    assert result["success"] is not head_changed
    assert bodies == ([] if head_changed else ["Review"])
    assert repo.get_pull.call_count == 3
    assert repo.get_commit.call_count == (2 if head_changed else 3)
