"""Bounded model patch evidence from two installation-verified Git objects."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from backend.services.issues.unified_diff import parse_file_patch

if TYPE_CHECKING:
    from backend.services.ai_reviewer.tools.pinned_repo_adapter import PinnedRepoAdapter
    from backend.services.pr_analyzer import PRFileInfo

_SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_SECTION = re.compile(rb"(?m)^diff --git ")
_GIT_STATUS = {
    "A": "added",
    "D": "removed",
    "M": "modified",
    "R": "renamed",
    "C": "copied",
    "T": "changed",
}
_REGULAR_MODES = {"000000", "100644", "100755"}
_MAX_METADATA = 1024 * 1024
_MAX_PATCH = 8 * 1024 * 1024
_MAX_FILE_PATCH = 128 * 1024
_DIFF = (
    "diff",
    "--no-ext-diff",
    "--no-textconv",
    "--no-color",
    "--find-renames=50%",
    "--diff-algorithm=myers",
    "--ignore-submodules=none",
    "--submodule=short",
)


@dataclass(frozen=True)
class _ChangedPath:
    path: str
    previous_path: str | None
    status: str
    regular_file: bool


@dataclass(frozen=True)
class LocalFilePatch:
    patch: str | None = None
    unavailable: str | None = None


@dataclass(frozen=True)
class LocalPRDiff:
    patches: dict[str, LocalFilePatch]
    unavailable: str | None = None

    @property
    def complete(self) -> bool:
        return self.unavailable is None and all(
            value.patch for value in self.patches.values()
        )


def _changed_paths(raw: bytes) -> list[_ChangedPath]:
    fields = raw.split(b"\0")
    if fields.pop():
        raise ValueError("Unterminated Git path metadata")
    records = iter(fields)
    paths = []
    for record in records:
        old_mode, new_mode, _, _, code = record.decode("ascii").split()
        first = next(records).decode("utf-8")
        renamed = code[0] in {"C", "R"}
        paths.append(
            _ChangedPath(
                next(records).decode("utf-8") if renamed else first,
                first if renamed else None,
                _GIT_STATUS[code[0]],
                old_mode.removeprefix(":") in _REGULAR_MODES
                and new_mode in _REGULAR_MODES,
            )
        )
    return paths


def _file_patch(
    section: bytes, actual: _ChangedPath, expected: PRFileInfo
) -> LocalFilePatch:
    if not actual.regular_file:
        return LocalFilePatch(unavailable="non_regular_file")
    if len(section) > _MAX_FILE_PATCH:
        return LocalFilePatch(unavailable="file_patch_size_limit")
    lines = section.split(b"\n")
    first_hunk = next(
        (index for index, line in enumerate(lines) if line.startswith(b"@@ ")), None
    )
    if first_hunk is None:
        binary = any(line.startswith(b"Binary files ") for line in lines)
        unavailable = "binary" if binary else "metadata_only"
        return LocalFilePatch(unavailable=unavailable)
    try:
        patch = b"\n".join(lines[first_hunk:]).decode("utf-8").removesuffix("\n")
        parse_file_patch(
            patch, additions=expected.additions, deletions=expected.deletions
        )
    except ValueError:
        return LocalFilePatch(unavailable="unverified_patch")
    return LocalFilePatch(patch=patch)


def load_local_pr_diff(
    repo: PinnedRepoAdapter,
    *,
    base_sha: str | None,
    head_sha: str | None,
    expected_files: list[PRFileInfo],
) -> LocalPRDiff:
    """Check the Git path/status manifest before exposing textual hunks."""
    if (
        not isinstance(base_sha, str)
        or not _SHA.fullmatch(base_sha)
        or not isinstance(head_sha, str)
        or not _SHA.fullmatch(head_sha)
        or base_sha != repo.verified_diff_base_sha
        or head_sha != repo.commit_sha
    ):
        return LocalPRDiff({}, "comparison_objects_unavailable")

    expected = {item.path: item for item in expected_files}
    if len(expected) != len(expected_files):
        return LocalPRDiff({}, "unverified_change_manifest")
    try:
        for sha in (base_sha, head_sha):
            if (
                repo._git("cat-file", "-t", sha, max_output_bytes=64).strip()
                != b"commit"
            ):
                return LocalPRDiff({}, "comparison_objects_unavailable")
        metadata = repo._git(
            *_DIFF,
            "--raw",
            "-z",
            base_sha,
            head_sha,
            "--",
            max_output_bytes=_MAX_METADATA,
        )
        actual = _changed_paths(metadata)
        if set(expected) != {item.path for item in actual} or len(actual) != len(
            expected
        ):
            return LocalPRDiff({}, "unverified_change_manifest")
        for item in actual:
            admitted = expected[item.path]
            if (
                item.status != admitted.status
                or item.previous_path != admitted.previous_path
            ):
                return LocalPRDiff({}, "unverified_change_manifest")

        # Git uses one ordering for both projections of this identical diff.
        raw_patch = repo._git(
            *_DIFF, "--patch", base_sha, head_sha, "--", max_output_bytes=_MAX_PATCH
        )
        sections = _SECTION.split(raw_patch)
        if sections[0] or len(sections) != len(actual) + 1:
            return LocalPRDiff({}, "unverified_patch_manifest")
        return LocalPRDiff(
            {
                item.path: _file_patch(section, item, expected[item.path])
                for item, section in zip(actual, sections[1:], strict=True)
            }
        )
    except OverflowError:
        return LocalPRDiff({}, "diff_output_limit")
    except RuntimeError, OSError, ValueError, KeyError, IndexError, StopIteration:
        return LocalPRDiff({}, "local_diff_unavailable")
