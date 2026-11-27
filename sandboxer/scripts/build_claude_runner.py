"""Stage the Claude Code binary from a pinned official Agent SDK wheel."""

from __future__ import annotations

import argparse
import os
import shutil
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path
from zipfile import BadZipFile, ZipFile

if __package__:
    from .build_codex_runner import build_launcher, validate_static_elf
    from .runner_asset import (
        RUNNER_BASE_IMAGE,
        copy_verified_asset,
        validate_elf_architecture,
        write_docker_context,
    )
else:
    from build_codex_runner import build_launcher, validate_static_elf
    from runner_asset import (
        RUNNER_BASE_IMAGE,
        copy_verified_asset,
        validate_elf_architecture,
        write_docker_context,
    )

SDK_VERSION = "0.2.185"
_WHEEL_BINARY = "claude_agent_sdk/_bundled/claude"


@dataclass(frozen=True)
class ReleaseWheel:
    arch: str
    elf_machine: int
    size: int
    sha256: str
    executable: str = _WHEEL_BINARY

    @property
    def filename(self) -> str:
        return f"claude_agent_sdk-{SDK_VERSION}-py3-none-manylinux_2_17_{self.arch}.whl"


# File digests from the official Claude Agent SDK package release.
WHEELS = {
    "linux/amd64": ReleaseWheel(
        "x86_64",
        62,
        164_658_738,
        "6ec5b15eecb55d8756b1adb49e6aa9f056bbfb2df0c65ba65bab8e00144cdd52",
    ),
    "linux/arm64": ReleaseWheel(
        "aarch64",
        183,
        164_044_309,
        "282b115abed65be9e8b73d775308e554acf7c4278fa811eacbec08edca3b8c8d",
    ),
}
_DOCKERFILE = f"""FROM {RUNNER_BASE_IMAGE}
LABEL org.opencontainers.image.source="https://github.com/anthropics/claude-agent-sdk-python" \\
      org.sakura-ai.claude.sdk.version="{SDK_VERSION}" \\
      org.sakura-ai.claude.metered="v1"
COPY --chmod=0555 claude sakura-provider-launcher /usr/local/bin/
ENV HOME=/home/agent XDG_CONFIG_HOME=/home/agent/.config \\
    XDG_CACHE_HOME=/home/agent/.cache DISABLE_AUTOUPDATER=1 \\
    CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1
WORKDIR /workspace
USER 65532:65532
ENTRYPOINT ["/usr/local/bin/claude"]
""".encode()


def extract_cli(verified: Path, binary: Path) -> None:
    with ZipFile(verified) as archive:
        entries = [
            entry for entry in archive.infolist() if entry.filename == _WHEEL_BINARY
        ]
        if len(entries) != 1:
            raise ValueError("Pinned wheel must contain one bundled Claude Code binary")
        entry = entries[0]
        kind = stat.S_IFMT(entry.external_attr >> 16)
        if (
            kind not in (0, stat.S_IFREG)
            or not 1_000_000 <= entry.file_size <= 512 * 1024 * 1024
        ):
            raise ValueError("Pinned wheel has no regular bundled Claude Code binary")
        with archive.open(entry) as source, binary.open("xb") as output:
            shutil.copyfileobj(source, output, 1024 * 1024)


def stage_runner(source: Path, output: Path, release: ReleaseWheel) -> None:
    output = output.absolute()
    if os.path.lexists(output):
        raise ValueError("Refusing to replace an existing runner build context")
    with tempfile.TemporaryDirectory(
        prefix=".claude-runner-", dir=output.parent
    ) as temp:
        private = Path(temp)
        verified = private / "sdk.whl"
        binary = private / "claude"
        launcher = private / "sakura-provider-launcher"
        context = private / "context.tar"
        copy_verified_asset(source, verified, release)
        extract_cli(verified, binary)
        validate_elf_architecture(binary, release.elf_machine)
        go_arch = {"x86_64": "amd64", "aarch64": "arm64"}[release.arch]
        build_launcher(launcher, go_arch, private)
        validate_static_elf(launcher, release.elf_machine)
        write_docker_context(
            context, _DOCKERFILE, binary, "claude",
            additional_executables=(("sakura-provider-launcher", launcher),),
        )
        os.link(context, output)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--platform", required=True, choices=WHEELS)
    parser.add_argument(
        "--asset", required=True, type=Path, help="Official pinned SDK wheel"
    )
    parser.add_argument(
        "--output", required=True, type=Path, help="New Docker build context .tar"
    )
    options = parser.parse_args()
    release = WHEELS[options.platform]
    try:
        stage_runner(options.asset, options.output, release)
    except (OSError, ValueError, BadZipFile) as error:
        parser.exit(2, f"{error}\nExpected wheel: {release.filename}\n")
    print(options.output.absolute())


if __name__ == "__main__":
    main()
