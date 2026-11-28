"""A GitHub PR can read and publish only the head admitted for this turn."""

import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from backend.core.github_app import GitHubAppClient
from backend.services import pr_repository_snapshot
from backend.services.ai_reviewer import reviewer as reviewer_module
from backend.services.ai_reviewer.token_tracker import TokenTracker
from backend.services.ai_reviewer.tools.diff_tool import DiffToolHandler
from backend.services.issues import repository_snapshot
from backend.services.pr_analyzer import PRAnalyzer
from backend.services.pr_diff_scope import (
    PRDiffScope,
    PRHeadChanged,
    load_pr_diff_scope,
)
from backend.services.pr_repository_snapshot import (
    PRHeadEvidence,
    PRSnapshotUnavailable,
    open_pr_snapshot,
)
from tests.platform_runtime_fixture import install_platform_runtime


def _git(path, *args):
    return subprocess.check_output(["git", "-C", str(path), *args], text=True).strip()


@pytest.mark.asyncio
@pytest.mark.parametrize("base_available", [True, False])
async def test_authorized_pr_ref_must_solely_realize_the_admitted_head(
    monkeypatch, tmp_path, base_available
):
    _git(tmp_path, "init", "--quiet")
    _git(tmp_path, "config", "user.name", "Fixture")
    _git(tmp_path, "config", "user.email", "fixture@example.test")
    (tmp_path / "a.py").write_text("previous = 0\n", encoding="utf-8")
    _git(tmp_path, "add", "a.py")
    _git(tmp_path, "commit", "-qm", "baseline")
    base = _git(tmp_path, "rev-parse", "HEAD")
    (tmp_path / "a.py").write_text("admitted = 1\n", encoding="utf-8")
    _git(tmp_path, "add", "a.py")
    _git(tmp_path, "commit", "-qm", "admitted")
    head = _git(tmp_path, "rev-parse", "HEAD")
    (tmp_path / "a.py").write_text("uncommitted = 2\n", encoding="utf-8")
    expected = "https://github.com/owner/repo.git"
    actual = head
    calls = []

    class Runner:
        def __init__(self, *_args):
            pass

        async def run_args(self, argv, **kwargs):
            calls.append((argv, kwargs))
            if argv[1] == "rev-parse":
                if argv[2] == "refs/sakura/pr-diff-base^{commit}":
                    return SimpleNamespace(
                        returncode=0, stdout=base if base_available else "f" * 40
                    )
                return SimpleNamespace(returncode=0, stdout=actual)
            return SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr(repository_snapshot, "TrustedGitRunner", Runner)
    monkeypatch.setattr(pr_repository_snapshot, "TrustedGitRunner", Runner)
    monkeypatch.setattr(
        repository_snapshot.AgentTeamWorkspaceService,
        "ensure_base_workspace",
        lambda *_: tmp_path,
    )
    github_app = SimpleNamespace(
        integration=SimpleNamespace(
            get_installation=Mock(return_value=SimpleNamespace(id=6)),
            get_access_token=Mock(
                return_value=SimpleNamespace(token="test-installation-token")
            ),
        )
    )
    github_repo = SimpleNamespace(full_name="owner/repo", id=42)
    data = {
        "repo_full_name": "owner/repo",
        "repository_external_id": 42,
        "installation_id": 6,
        "source_system_instance": "github.com",
        "pr_number": 3,
        "fork_clone_url": "https://example.test/untrusted/fork.git",
    }
    async with open_pr_snapshot(
        github_app, github_repo, data, head, diff_base_sha=base
    ) as adapter:
        assert adapter.get_contents("a.py").decoded_content == b"admitted = 1\n"
        assert adapter.verified_diff_base_sha == (base if base_available else None)
        with pytest.raises(ValueError):
            adapter.get_contents("a.py", "main")
    fetch, kwargs = calls[1]
    assert fetch == [
        "git",
        "fetch",
        "--depth=1",
        "--no-tags",
        expected,
        "refs/pull/3/head",
    ]
    assert kwargs["trusted_expected_remote"] == expected
    assert kwargs["credential_token"] not in fetch
    base_fetch, base_kwargs = calls[3]
    assert base_fetch == [
        "git",
        "fetch",
        "--depth=1",
        "--no-tags",
        "--no-write-fetch-head",
        expected,
        f"{base}:refs/sakura/pr-diff-base",
    ]
    assert base_kwargs["trusted_expected_remote"] == expected
    assert base_kwargs["credential_token"] == kwargs["credential_token"]

    actual = "b" * 40
    with pytest.raises(PRSnapshotUnavailable):
        async with open_pr_snapshot(github_app, github_repo, data, head):
            pytest.fail("A moved PR ref entered the analysis")
    count = len(calls)
    with pytest.raises(PRSnapshotUnavailable, match="installation"):
        async with open_pr_snapshot(
            github_app, github_repo, {**data, "installation_id": 7}, head
        ):
            pytest.fail("The repository was fetched with a different installation")
    assert len(calls) == count


def test_incremental_scope_retains_only_github_net_line_anchors():
    def file(patch):
        return SimpleNamespace(
            filename="a.py",
            status="modified",
            additions=1,
            deletions=0,
            changes=1,
            patch=patch,
        )

    scope = PRDiffScope(
        [file("@@ -9,0 +10 @@\n+delta")],
        [],
        [file("@@ -0,0 +1 @@\n+net")],
        [],
        "a" * 40,
        "b" * 40,
        True,
    )
    analysis = PRAnalyzer().analyze_scope(
        {"pr_id": 1, "pr_number": 3, "repo_full_name": "owner/repo"}, scope
    )
    assert analysis.head_sha == "b" * 40
    assert analysis.is_incremental
    assert analysis.code_files[0].patch.endswith("+delta")
    assert analysis.changed_lines_map == {"a.py": {1}}


@pytest.mark.parametrize("before_load", [True, False])
def test_diff_reads_identify_superseded_head(before_load):
    old_head = "a" * 40
    new_head = "b" * 40
    pr = SimpleNamespace(
        head=SimpleNamespace(sha=new_head if before_load else old_head),
        base=SimpleNamespace(sha="c" * 40),
        changed_files=0,
        get_files=Mock(return_value=[]),
        get_commits=Mock(return_value=[]),
    )
    pr.update = lambda: setattr(pr.head, "sha", new_head)
    repo = SimpleNamespace(get_pull=lambda _: pr)

    with pytest.raises(PRHeadChanged, match="PR head changed"):
        load_pr_diff_scope(repo, 3, head_sha=old_head)

    assert pr.get_files.call_count == (0 if before_load else 1)


@pytest.mark.parametrize("current", [True, False])
@pytest.mark.parametrize("base_current", [True, False])
@pytest.mark.parametrize("event", ["APPROVE", "COMMENT", "REQUEST_CHANGES"])
def test_review_publication_checks_the_exact_reviewed_head(
    event, current, base_current
):
    sha = "a" * 40
    create_review = Mock(return_value=SimpleNamespace(id=5))
    pr = SimpleNamespace(
        head=SimpleNamespace(sha=sha if current else "b" * 40),
        base=SimpleNamespace(sha="c" * 40 if base_current else "d" * 40),
        create_review=create_review,
    )
    commit = object()
    repo = SimpleNamespace(get_pull=lambda _: pr, get_commit=Mock(return_value=commit))
    app = object.__new__(GitHubAppClient)
    app.get_repo_client = lambda *_: SimpleNamespace(get_repo=lambda _: repo)
    result = app.submit_review_with_inline_comments(
        "owner",
        "repo",
        3,
        event,
        "reviewed",
        expected_head_sha=sha,
        expected_base_sha="c" * 40,
    )
    if current and base_current:
        assert result["success"]
        create_review.assert_called_once_with(
            body="reviewed", comments=[], event=event, commit=commit
        )
    else:
        assert result == {
            "success": False,
            "status_code": 409,
            "evidence_changed": True,
            "head_changed": not current,
        }
        create_review.assert_not_called()
        repo.get_commit.assert_not_called()


@pytest.mark.asyncio
async def test_model_tool_turn_uses_one_repository_and_diff_head(monkeypatch):
    tool = {"function": {"name": "get_file_diff"}, "type": "function"}

    def reply(index):
        calls = (
            [
                {
                    "id": f"diff_{index}",
                    "type": "function",
                    "function": {
                        "name": "get_file_diff",
                        "arguments": '{"file_path":"a.py"}',
                    },
                }
            ]
            if index < 3
            else []
        )
        return SimpleNamespace(
            choices=[
                SimpleNamespace(message=SimpleNamespace(content="", tool_calls=calls))
            ],
            usage=SimpleNamespace(prompt_tokens=10, completion_tokens=20),
        )

    def evidence(sha, patch):
        return PRHeadEvidence(
            sha,
            SimpleNamespace(commit_sha=sha),
            SimpleNamespace(head_sha=sha),
            {
                "files": [{"path": "a.py", "patch": patch}],
                "transient_model_context": AsyncMock(return_value=None),
            },
        )

    old = evidence("a" * 40, "old")
    new = evidence("b" * 40, "new")
    selected = old
    turn = 0
    diff = DiffToolHandler()
    diff.set_files_data(old.context["files"])
    tool_reads = []

    async def pending():
        nonlocal turn, selected
        turn += 1
        if turn == 2:
            selected = new
            return {"role": "user", "content": "new head admitted"}
        return None

    async def handle(call, repo, pr):
        assert pr is None
        assert call.function.name == "get_file_diff"
        result = await diff.get_file_diff("a.py")
        tool_reads.append((repo.commit_sha, result["diff"]))
        return result

    async def invoke(**kwargs):
        assert (
            kwargs["transient_context"] is selected.context["transient_model_context"]
        )
        if turn == 2:
            assert kwargs["messages"][-1]["content"] == "new head admitted"
        return reply(turn)

    install_platform_runtime(monkeypatch)
    reviewer = reviewer_module.AIReviewer.__new__(reviewer_module.AIReviewer)
    reviewer.api_client = SimpleNamespace(
        resolve_role_model_context=AsyncMock(return_value=("fixture", 100000)),
        call_with_retry=invoke,
    )
    reviewer._parse_or_repair_review = AsyncMock(return_value={})
    await reviewer._run_tool_loop(
        messages=[],
        system_prompt="review",
        strategy="standard",
        enabled_tools=[tool],
        repo=None,
        pr=None,
        tracker=TokenTracker(),
        context=old.context,
        tool_handler=SimpleNamespace(diff_tool=diff, handle_tool_call=handle),
        head_evidence=lambda: selected,
        pending_user_message_callback=pending,
    )
    assert tool_reads == [(old.head_sha, "old"), (new.head_sha, "new")]
