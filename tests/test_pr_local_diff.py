"""Local model evidence must correspond to both admitted Git objects."""

import subprocess
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from backend.services import pr_local_diff
from backend.services.ai_reviewer import reviewer as reviewer_module
from backend.services.ai_reviewer.tools.diff_tool import DiffToolHandler
from backend.services.ai_reviewer.tools.pinned_repo_adapter import PinnedRepoAdapter
from backend.services.pr_analyzer import PRAnalyzer, PRFileInfo
from backend.services.pr_diff_scope import PRDiffScope, load_pr_diff_scope
from backend.services.pr_repository_snapshot import PRHeadEvidence


def _git(path, *args):
    return subprocess.check_output(["git", "-C", str(path), *args], text=True).strip()


@pytest.fixture
def tree_pair(tmp_path):
    _git(tmp_path, "init", "--quiet")
    _git(tmp_path, "config", "user.name", "Fixture")
    _git(tmp_path, "config", "user.email", "fixture@example.test")
    _git(tmp_path, "config", "core.autocrlf", "false")
    old_name, new_name = "old example.py", "例 new.py"
    (tmp_path / old_name).write_bytes(b"base = 1\nsetup = 2\nfinish = 3\n")
    (tmp_path / "gone.py").write_bytes(b"removed = True\n")
    (tmp_path / "picture.bin").write_bytes(b"a\x00a")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "baseline")
    base_sha = _git(tmp_path, "rev-parse", "HEAD")
    _git(tmp_path, "mv", old_name, new_name)
    (tmp_path / new_name).write_bytes(b"base = 1\nsetup = 2\nfinish = 3\nlocal = 4\n")
    (tmp_path / "picture.bin").write_bytes(b"b\x00b")
    _git(tmp_path, "rm", "gone.py")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "head")
    head_sha = _git(tmp_path, "rev-parse", "HEAD")
    files = [
        PRFileInfo(new_name, "renamed", 1, 0, 1, previous_path=old_name),
        PRFileInfo("gone.py", "removed", 0, 1, 1),
        PRFileInfo("picture.bin", "modified", 0, 0, 0),
    ]
    repo = PinnedRepoAdapter(
        str(tmp_path),
        "owner/repo",
        head_sha,
        verified_diff_base_sha=base_sha,
    )
    return SimpleNamespace(
        repo=repo,
        base=base_sha,
        head=head_sha,
        files=files,
        new_name=new_name,
        old_name=old_name,
    )


def _collect(pair, *, files=None, base=None):
    return pr_local_diff.load_local_pr_diff(
        pair.repo,
        base_sha=base or pair.base,
        head_sha=pair.head,
        expected_files=pair.files if files is None else files,
    )


@pytest.mark.asyncio
async def test_real_git_rename_delete_binary_and_old_path_lookup(tree_pair):
    pair = tree_pair
    result = _collect(pair)
    assert result.unavailable is None
    assert "+local = 4" in result.patches[pair.new_name].patch
    assert "-removed = True" in result.patches["gone.py"].patch
    assert result.patches["picture.bin"].patch is None
    assert result.patches["picture.bin"].unavailable == "binary"
    assert not result.complete

    tools = DiffToolHandler()
    tools.set_files_data(
        [
            {
                "path": pair.new_name,
                "previous_path": pair.old_name,
                "status": "renamed",
                "patch": result.patches[pair.new_name].patch,
                "patch_source": "local_git",
            }
        ]
    )
    evidence = await tools.get_file_diff(pair.old_name)
    assert evidence["file_path"] == pair.new_name
    assert evidence["previous_path"] == pair.old_name
    assert evidence["patch_source"] == "local_git"
    assert tools.delivered_patch_paths == {pair.new_name}


def test_manifest_and_hunk_mismatches_withhold_unverified_evidence(tree_pair):
    pair = tree_pair
    wrong_path = replace(pair.files[0], previous_path="unexpected.py")
    mismatch = _collect(pair, files=[wrong_path, *pair.files[1:]])
    assert mismatch.unavailable == "unverified_change_manifest"
    assert mismatch.patches == {}
    wrong_count = replace(pair.files[0], additions=99)
    partial = _collect(pair, files=[wrong_count, *pair.files[1:]])
    assert partial.patches[pair.new_name].unavailable == "unverified_patch"
    assert not partial.complete
    missing = _collect(pair, base="f" * 40)
    assert missing.unavailable == "comparison_objects_unavailable"


def test_local_patch_limits_preserve_explicit_unavailable_state(monkeypatch, tree_pair):
    monkeypatch.setattr(pr_local_diff, "_MAX_FILE_PATCH", 20)
    per_file = _collect(tree_pair)
    assert per_file.patches[tree_pair.new_name].unavailable == "file_patch_size_limit"
    monkeypatch.setattr(pr_local_diff, "_MAX_PATCH", 16)
    aggregate = _collect(tree_pair)
    assert aggregate.unavailable == "diff_output_limit"
    assert not aggregate.complete


def test_model_context_reads_only_local_patches_and_preserves_publication_anchors(
    tree_pair,
):
    pair = tree_pair
    files = [
        SimpleNamespace(
            filename=f.path,
            previous_filename=f.previous_path,
            status=f.status,
            additions=f.additions,
            deletions=f.deletions,
            changes=f.changes,
            patch="@@ -9,0 +10 @@\n+only GitHub anchor",
        )
        for f in pair.files
    ]
    scope = PRDiffScope(
        files, [], files, [], pair.base, pair.head, diff_base_sha=pair.base
    )
    analyzer = PRAnalyzer()
    analysis = analyzer.analyze_scope(
        {"pr_id": 1, "pr_number": 2, "repo_full_name": "owner/repo"}, scope
    )
    context = analyzer._prepare_review_context_sync(analysis, None, code_repo=pair.repo)
    file_context = {file["path"]: file for file in context["files"]}
    assert "+local = 4" in file_context[pair.new_name]["patch"]
    assert "only GitHub anchor" not in file_context[pair.new_name]["patch"]
    assert 10 in context["changed_lines_map"][pair.new_name]
    assert not context["local_diff_complete"]

    unverified_repo = PinnedRepoAdapter(pair.repo.repo_path, "owner/repo", pair.head)
    unavailable = analyzer._prepare_review_context_sync(
        analysis, None, code_repo=unverified_repo
    )
    assert not unavailable["local_diff_complete"]
    assert all("patch" not in file for file in unavailable["files"])


def test_uses_verified_net_merge_base_and_linear_before():
    target, merge_base, head, before = (digit * 40 for digit in "abcd")
    pr = SimpleNamespace(
        head=SimpleNamespace(sha=head),
        base=SimpleNamespace(sha=target),
        changed_files=0,
        get_files=list,
        get_commits=list,
        update=lambda: None,
    )
    calls = []

    def compare(left, right):
        calls.append((left, right))
        return SimpleNamespace(
            base_commit=SimpleNamespace(sha=left),
            merge_base_commit=SimpleNamespace(
                sha=merge_base if left == target else before
            ),
            status="ahead",
            files=[],
            commits=[],
            total_commits=0,
        )

    repo = SimpleNamespace(get_pull=lambda _: pr, compare=compare)
    net = load_pr_diff_scope(repo, 2, head_sha=head)
    assert net.diff_base_sha == merge_base and net.pr_base_sha == target
    incremental = load_pr_diff_scope(repo, 2, before_sha=before, head_sha=head)
    assert incremental.is_incremental and incremental.diff_base_sha == before
    assert calls == [(target, head), (before, head)]


@pytest.mark.asyncio
@pytest.mark.parametrize("verified", [False, True])
async def test_approval_requires_verified_local_patch_even_if_model_read_the_file(
    monkeypatch, tree_pair, verified
):
    head = tree_pair.head
    analysis = SimpleNamespace(head_sha=head, is_incremental=False, total_files=1)
    context = {
        "analysis": analysis,
        "files": [
            {
                "path": "a.py",
                "additions": 1,
                "deletions": 0,
                "patch": "@@ -0,0 +1 @@\n+line",
            }
        ],
        "local_diff_complete": verified,
    }
    evidence = PRHeadEvidence(head, tree_pair.repo, analysis, context)
    reviewer = reviewer_module.AIReviewer.__new__(reviewer_module.AIReviewer)
    reviewer._refresh_ai_clients = lambda: None
    reviewer._refresh_runtime_config = lambda: None
    reviewer.prompt_builder = SimpleNamespace(
        build_system_prompt=lambda *_args, **_kwargs: "system",
        build_user_message=lambda *_args, **_kwargs: "user",
    )
    reviewer.tool_manager = SimpleNamespace(
        get_enabled_tools=AsyncMock(return_value=[])
    )
    reviewer.tool_handler = SimpleNamespace(
        with_diff_tool=lambda diff_tool: SimpleNamespace(diff_tool=diff_tool)
    )
    monkeypatch.setattr(
        reviewer_module, "get_user_dynamic_config", AsyncMock(return_value="en")
    )

    async def model_loop(**kwargs):
        assert "diff" in await kwargs["tool_handler"].diff_tool.get_file_diff("a.py")
        return {}

    reviewer._run_tool_loop = model_loop
    review = await reviewer.review_pr_with_tools(
        context, "quick", None, None, head_evidence=lambda: evidence
    )
    assert review["approval_evidence"]["complete"] is verified
    assert review["approval_evidence"]["delivered_patches"] == 1
