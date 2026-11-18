"""Issue code evidence admission and no-repin behavior."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.models.database import IssueRepositorySnapshot
from backend.services.issues import repository_snapshot as service

_FIRST = "a" * 40
_SECOND = "b" * 40


@pytest.mark.asyncio
async def test_issue_retry_reuses_admitted_sha_after_default_branch_moves(
    tmp_path, monkeypatch
):
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{(tmp_path / 'issue-snapshots.db').as_posix()}"
    )
    async with engine.begin() as conn:
        await conn.run_sync(IssueRepositorySnapshot.__table__.create)
    monkeypatch.setattr(service.database, "async_session", async_sessionmaker(engine))
    branch = SimpleNamespace(commit=SimpleNamespace(sha=_FIRST))
    requested = []

    def get_branch(name):
        requested.append(name)
        return branch

    repo = SimpleNamespace(
        id=42, full_name="owner/demo", default_branch="main", get_branch=get_branch
    )
    materialize = AsyncMock()
    monkeypatch.setattr(service, "_materialize", materialize)
    monkeypatch.setattr(service, "_installation_token", lambda *_: "fixture-only")
    monkeypatch.setattr(
        service,
        "PinnedRepoAdapter",
        lambda _path, _name, sha: SimpleNamespace(commit_sha=sha),
    )

    async def open_attempt(delivery):
        async with service.open_issue_snapshot(
            object(),
            repo,
            expected_repository="owner/demo",
            repository_external_id="42",
            issue_number=7,
            execution_key=("delivery", delivery),
        ) as snapshot:
            return snapshot.commit_sha

    try:
        assert await open_attempt("first") == _FIRST
        branch.commit.sha = _SECOND
        assert await open_attempt("first") == _FIRST
        assert await open_attempt("second") == _SECOND
        assert requested == ["main", "main"]
        assert [call.args[2] for call in materialize.await_args_list] == [
            _FIRST,
            _FIRST,
            _SECOND,
        ]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_issue_snapshot_rejects_mismatching_installation_identity(monkeypatch):
    materialize = AsyncMock()
    monkeypatch.setattr(service, "_materialize", materialize)
    with pytest.raises(service.IssueSnapshotUnavailable, match="identity"):
        async with service.open_issue_snapshot(
            object(),
            SimpleNamespace(id=42, full_name="owner/demo"),
            expected_repository="owner/demo",
            repository_external_id="43",
            issue_number=7,
            execution_key=("delivery", "delivery"),
        ):
            pytest.fail("an unauthorized repository became code evidence")
    materialize.assert_not_awaited()


@pytest.mark.asyncio
async def test_issue_snapshot_fetches_only_the_persisted_object(tmp_path, monkeypatch):
    observed = []

    async def git(args, **kwargs):
        observed.append((args, kwargs))
        return SimpleNamespace(
            returncode=0,
            stdout=f"{_FIRST}\n" if args[1] == "rev-parse" else "",
        )

    monkeypatch.setattr(
        service, "TrustedGitRunner", lambda *_: SimpleNamespace(run_args=git)
    )
    await service._materialize(tmp_path, "owner/demo", _FIRST, "fixture-token")

    args, kwargs = observed[1]
    assert args == [
        "git",
        "fetch",
        "--depth=1",
        "--no-tags",
        "https://github.com/owner/demo.git",
        _FIRST,
    ]
    assert kwargs["trusted_expected_remote"] == "https://github.com/owner/demo.git"
    assert kwargs["credential_token"] not in args
