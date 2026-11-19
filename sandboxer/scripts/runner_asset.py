"""Verify a pinned release archive and copy its expected executable."""

from __future__ import annotations

import hashlib
import shutil
import tarfile
from pathlib import Path
from typing import Protocol

_BUFFER_BYTES = 1024 * 1024


class PinnedExecutableAsset(Protocol):
    @property
    def size(self) -> int: ...

    @property
    def sha256(self) -> str: ...

    @property
    def executable(self) -> str: ...


def copy_verified_asset(
    source: Path, verified: Path, release: PinnedExecutableAsset
) -> None:
    """Copy the archive to a private path before making the trust decision."""
    digest = hashlib.sha256()
    length = 0
    with source.open("rb") as supplied, verified.open("xb") as copied:
        while chunk := supplied.read(_BUFFER_BYTES):
            length += len(chunk)
            if length > release.size:
                raise ValueError(
                    "Runner release asset size does not match the pinned file"
                )
            digest.update(chunk)
            copied.write(chunk)
    if length != release.size or digest.hexdigest() != release.sha256:
        raise ValueError("Runner release asset SHA256 or size does not match")


def extract_executable(
    verified: Path, executable: Path, release: PinnedExecutableAsset
) -> None:
    with tarfile.open(verified, "r:gz") as archive:
        selected = [
            member
            for member in archive
            if member.name.removeprefix("./") == release.executable
        ]
        if (
            len(selected) != 1
            or not selected[0].isfile()
            or not 1_000_000 <= selected[0].size <= 512 * _BUFFER_BYTES
        ):
            raise ValueError(
                "Pinned asset does not contain the expected regular executable"
            )
        with (
            archive.extractfile(selected[0]) as source,
            executable.open("xb") as output,
        ):
            shutil.copyfileobj(source, output, _BUFFER_BYTES)
