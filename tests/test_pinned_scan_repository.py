import shutil
import subprocess

import pytest

from backend.services.ai_reviewer.tools.pinned_repo_adapter import PinnedRepoAdapter


@pytest.mark.skipif(shutil.which("git") is None, reason="requires a local Git fixture")
def test_scan_evidence_reads_only_regular_files_at_the_admitted_commit(tmp_path):
    def git(*args):
        return subprocess.check_output(
            [
                "git",
                "-c",
                "user.email=ci@example.test",
                "-c",
                "user.name=CI Fixture",
                *args,
            ],
            cwd=tmp_path,
            stderr=subprocess.DEVNULL,
        )

    git("init", "-q")
    content = tmp_path / "docs" / "README.md"
    content.parent.mkdir()
    content.write_text("first commit\n", encoding="utf-8")
    git("add", "docs/README.md")
    git("commit", "-qm", "fixture")
    pinned = git("rev-parse", "HEAD").decode().strip()
    content.write_text("next commit\n", encoding="utf-8")
    git("add", "docs/README.md")
    git("commit", "-qm", "new branch head")
    (tmp_path / "local.py").write_text("pending\n", encoding="utf-8")

    repo = PinnedRepoAdapter(str(tmp_path), "owner/demo", pinned)

    assert repo.get_contents("docs/README.md").decoded_content == b"first commit\n"
    assert [entry.path for entry in repo.get_git_tree(pinned, recursive=True).tree] == [
        "docs",
        "docs/README.md",
    ]
    assert [entry.name for entry in repo.get_contents("docs")] == ["README.md"]
    with pytest.raises(FileNotFoundError):
        repo.get_contents("local.py")
    with pytest.raises(ValueError, match="selected commit"):
        repo.get_contents("docs/README.md", git("rev-parse", "HEAD").decode().strip())
    with pytest.raises(ValueError, match="committed file scope"):
        repo.get_contents(".git/config")
