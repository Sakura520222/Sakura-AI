"""Build a scratch Codex runner rootfs from a pinned offline release asset."""

from __future__ import annotations

import argparse
import hashlib
import io
import os
import shutil
import struct
import subprocess
import tarfile
import tempfile
from dataclasses import dataclass
from pathlib import Path

CODEX_RELEASE = "rust-v0.170.0"
_GITHUB_RELEASE = f"https://github.com/openai/codex/releases/download/{CODEX_RELEASE}"
_BUFFER_BYTES = 1024 * 1024


@dataclass(frozen=True)
class ReleaseAsset:
    arch: str
    go_arch: str
    elf_machine: int
    size: int
    sha256: str

    @property
    def executable(self) -> str:
        return f"codex-{self.arch}-unknown-linux-musl"

    @property
    def url(self) -> str:
        return f"{_GITHUB_RELEASE}/{self.executable}.tar.gz"


# Public GitHub asset digests from the exact openai/codex release metadata.
ASSETS = {
    "linux/amd64": ReleaseAsset(
        "x86_64",
        "amd64",
        62,
        119_025_052,
        "d054916ccd28a53820376b8d2f7c875184ca8f40fcd44bbabeb8ee240ce247f5",
    ),
    "linux/arm64": ReleaseAsset(
        "aarch64",
        "arm64",
        183,
        121_314_071,
        "0da6b061f6b5223901a5a73e841bd1466596e2ef620d68823360febed2ff7ebc",
    ),
}


def copy_verified_asset(source: Path, verified: Path, release: ReleaseAsset) -> None:
    """Copy to a private producer directory before using the trust decision."""
    digest = hashlib.sha256()
    length = 0
    with source.open("rb") as supplied, verified.open("xb") as copied:
        while chunk := supplied.read(_BUFFER_BYTES):
            length += len(chunk)
            if length > release.size:
                raise ValueError(
                    "Codex release asset size does not match the pinned file"
                )
            digest.update(chunk)
            copied.write(chunk)
    if length != release.size or digest.hexdigest() != release.sha256:
        raise ValueError("Codex release asset SHA256 or size does not match")


def extract_executable(verified: Path, executable: Path, release: ReleaseAsset) -> None:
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


def validate_static_elf(path: Path, machine: int) -> None:
    """Inspect bytes only. Never execute an asset on the build host."""
    with path.open("rb") as binary:
        header = binary.read(64)
        if len(header) != 64 or not header.startswith(b"\x7fELF\x02\x01\x01"):
            raise ValueError("Runner executable is not a little-endian ELF64 file")
        kind, actual_machine, version = struct.unpack_from("<HHI", header, 16)
        table_offset = struct.unpack_from("<Q", header, 32)[0]
        entry_size, entry_count = struct.unpack_from("<HH", header, 54)
        if (
            kind not in (2, 3)
            or version != 1
            or actual_machine != machine
            or entry_size != 56
            or not 1 <= entry_count <= 256
            or table_offset < len(header)
            or table_offset + entry_size * entry_count > path.stat().st_size
        ):
            raise ValueError("Runner ELF target or program headers do not match")
        binary.seek(table_offset)
        for _ in range(entry_count):
            entry = binary.read(entry_size)
            if struct.unpack_from("<I", entry)[0] == 3:
                raise ValueError("Scratch runner requires a static executable")


def build_launcher(output: Path, release: ReleaseAsset, private: Path) -> None:
    compiler = shutil.which("go")
    if compiler is None:
        raise ValueError("Go is required to build the fixed provider launcher")
    tmp = private / "go-tmp"
    tmp.mkdir()
    env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "CGO_ENABLED": "0",
        "GOOS": "linux",
        "GOARCH": release.go_arch,
        "GOTOOLCHAIN": "local",
        "GOENV": "off",
        "GOPROXY": "off",
        "GOSUMDB": "off",
        "GOCACHE": str(private / "go-cache"),
        "GOPATH": str(private / "go"),
        "GOMODCACHE": str(private / "gomod-cache"),
        "GOTMPDIR": str(tmp),
    }
    if os.name == "nt":
        env["SystemRoot"] = os.environ["SystemRoot"]
    subprocess.run(
        [compiler, "build", "-trimpath", "-buildvcs=false", "-o", str(output), "."],
        cwd=Path(__file__).resolve().parents[1] / "provider-launcher",
        env=env,
        check=True,
    )


def write_rootfs(archive_path: Path, codex: Path, launcher: Path) -> None:
    with tarfile.open(archive_path, "x", format=tarfile.PAX_FORMAT) as archive:
        for directory in (
            "etc",
            "home",
            "home/agent",
            "tmp",
            "usr",
            "usr/local",
            "usr/local/bin",
            "workspace",
        ):
            member = tarfile.TarInfo(directory)
            member.type = tarfile.DIRTYPE
            member.mode = 0o755
            archive.addfile(member)
        for name, content in (
            (
                "etc/passwd",
                b"agent:x:65532:65532:Sandbox agent:/home/agent:/usr/local/bin/codex\n",
            ),
            ("etc/group", b"agent:x:65532:\n"),
        ):
            member = tarfile.TarInfo(name)
            member.mode = 0o444
            member.size = len(content)
            archive.addfile(member, io.BytesIO(content))
        for name, path in (
            ("usr/local/bin/codex", codex),
            ("usr/local/bin/sakura-provider-launcher", launcher),
        ):
            member = tarfile.TarInfo(name)
            member.mode = 0o555
            member.size = path.stat().st_size
            with path.open("rb") as executable:
                archive.addfile(member, executable)


def build_runner(source: Path, output: Path, release: ReleaseAsset) -> None:
    output = output.absolute()
    if os.path.lexists(output):
        raise ValueError("Refusing to replace an existing runner artifact")
    with tempfile.TemporaryDirectory(
        prefix=".codex-runner-", dir=output.parent
    ) as temp:
        private = Path(temp)
        verified = private / "release.tar.gz"
        codex = private / "codex"
        launcher = private / "launcher"
        rootfs = private / "rootfs.tar"
        copy_verified_asset(source, verified, release)
        extract_executable(verified, codex, release)
        validate_static_elf(codex, release.elf_machine)
        build_launcher(launcher, release, private)
        validate_static_elf(launcher, release.elf_machine)
        write_rootfs(rootfs, codex, launcher)
        os.link(rootfs, output)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--platform", required=True, choices=ASSETS)
    parser.add_argument(
        "--asset", required=True, type=Path, help="Official pinned .tar.gz"
    )
    parser.add_argument(
        "--output", required=True, type=Path, help="New scratch rootfs .tar"
    )
    options = parser.parse_args()
    release = ASSETS[options.platform]
    try:
        build_runner(options.asset, options.output, release)
    except (
        OSError,
        ValueError,
        tarfile.TarError,
        subprocess.CalledProcessError,
    ) as error:
        parser.exit(2, f"{error}\nExpected asset: {release.url}\n")
    print(options.output.absolute())


if __name__ == "__main__":
    main()
