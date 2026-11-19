"""Stage a Docker build context from a pinned OpenCode ACP release asset."""

from __future__ import annotations

import argparse
import io
import os
import struct
import tarfile
import tempfile
from dataclasses import dataclass
from pathlib import Path

if __package__:
    from .runner_asset import copy_verified_asset, extract_executable
else:
    from runner_asset import copy_verified_asset, extract_executable

VERSION = "1.19.6"
_BASE_IMAGE = (
    "docker.io/library/node:26-bookworm-slim@"
    "sha256:5df79989ed685e09f0a98019db4cebfb22fb9df1a53c0161664a011f7ff6b0f1"
)


@dataclass(frozen=True)
class ReleaseAsset:
    arch: str
    elf_machine: int
    size: int
    sha256: str
    executable: str = "opencode"

    @property
    def url(self) -> str:
        return (
            f"https://github.com/anomalyco/opencode/releases/download/v{VERSION}/"
            f"opencode-linux-{self.arch}.tar.gz"
        )


# Digests and sizes from the immutable OpenCode release.
ASSETS = {
    "linux/amd64": ReleaseAsset(
        "x64",
        62,
        79_862_500,
        "47734e08968b30cc22a0bffb6d9feeed76ad4aa743213a12122040392d09a057",
    ),
    "linux/arm64": ReleaseAsset(
        "arm64",
        183,
        78_729_407,
        "5b68c1f4c5e75b4134e664cc8f36d634d64208d4fcfe5bcf3b48bab699c2dbac",
    ),
}

_DOCKERFILE = f"""FROM {_BASE_IMAGE}
LABEL org.opencontainers.image.version="{VERSION}" \\
      org.opencontainers.image.source="https://github.com/anomalyco/opencode"
COPY --chmod=0555 opencode /usr/local/bin/opencode
ENV HOME=/home/agent XDG_CONFIG_HOME=/home/agent/.config \\
    XDG_DATA_HOME=/home/agent/.local/share XDG_STATE_HOME=/home/agent/.local/state \\
    XDG_CACHE_HOME=/home/agent/.cache OPENCODE_DISABLE_AUTOUPDATE=1 \\
    OPENCODE_DISABLE_LSP_DOWNLOAD=1
WORKDIR /workspace
USER 65532:65532
ENTRYPOINT ["/usr/local/bin/opencode", "acp"]
""".encode()


def validate_elf(path: Path, machine: int) -> None:
    with path.open("rb") as binary:
        header = binary.read(20)
    if len(header) != 20 or not header.startswith(b"\x7fELF\x02\x01\x01"):
        raise ValueError("OpenCode runner is not a little-endian ELF64 executable")
    kind, actual_machine = struct.unpack_from("<HH", header, 16)
    if kind not in {2, 3} or actual_machine != machine:
        raise ValueError("OpenCode runner does not match the target architecture")


def stage_runner(source: Path, output: Path, release: ReleaseAsset) -> None:
    output = output.absolute()
    if os.path.lexists(output):
        raise ValueError("Refusing to replace an existing runner build context")
    with tempfile.TemporaryDirectory(
        prefix=".opencode-runner-", dir=output.parent
    ) as temp:
        private = Path(temp)
        verified = private / "release.tar.gz"
        executable = private / release.executable
        context = private / "context.tar"
        copy_verified_asset(source, verified, release)
        extract_executable(verified, executable, release)
        validate_elf(executable, release.elf_machine)
        with tarfile.open(context, "x") as archive:
            recipe = tarfile.TarInfo("Dockerfile")
            recipe.mode = 0o444
            recipe.size = len(_DOCKERFILE)
            archive.addfile(recipe, io.BytesIO(_DOCKERFILE))
            binary = tarfile.TarInfo("opencode")
            binary.mode = 0o555
            binary.size = executable.stat().st_size
            with executable.open("rb") as reader:
                archive.addfile(binary, reader)
        os.link(context, output)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--platform", required=True, choices=ASSETS)
    parser.add_argument(
        "--asset", required=True, type=Path, help="Official pinned .tar.gz"
    )
    parser.add_argument(
        "--output", required=True, type=Path, help="New Docker build context .tar"
    )
    options = parser.parse_args()
    release = ASSETS[options.platform]
    try:
        stage_runner(options.asset, options.output, release)
    except (OSError, ValueError, tarfile.TarError) as error:
        parser.exit(2, f"{error}\nExpected asset: {release.url}\n")
    print(options.output.absolute())


if __name__ == "__main__":
    main()
