"""Verify a pinned release archive and copy its expected executable."""

from __future__ import annotations

import hashlib
import io
import shutil
import struct
import tarfile
from pathlib import Path
from typing import Protocol

_BUFFER_BYTES = 1024 * 1024
RUNNER_BASE_IMAGE = (
    "docker.io/library/node:26-bookworm-slim@"
    "sha256:5df79989ed685e09f0a98019db4cebfb22fb9df1a53c0161664a011f7ff6b0f1"
)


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


def validate_elf_architecture(path: Path, machine: int) -> None:
    with path.open("rb") as binary:
        header = binary.read(20)
    if len(header) != 20 or not header.startswith(b"\x7fELF\x02\x01\x01"):
        raise ValueError("Runner is not a little-endian ELF64 executable")
    kind, actual_machine = struct.unpack_from("<HH", header, 16)
    if kind not in {2, 3} or actual_machine != machine:
        raise ValueError("Runner does not match the target architecture")


def write_docker_context(
    output: Path,
    dockerfile: bytes,
    executable: Path,
    executable_name: str,
    *,
    additional_executables: tuple[tuple[str, Path], ...] = (),
) -> None:
    with tarfile.open(output, "x") as archive:
        recipe = tarfile.TarInfo("Dockerfile")
        recipe.mode = 0o444
        recipe.size = len(dockerfile)
        archive.addfile(recipe, io.BytesIO(dockerfile))
        for name, source in ((executable_name, executable), *additional_executables):
            binary = tarfile.TarInfo(name)
            binary.mode = 0o555
            binary.size = source.stat().st_size
            with source.open("rb") as reader:
                archive.addfile(binary, reader)
