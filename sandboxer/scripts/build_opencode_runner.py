"""Stage a Docker build context from a pinned OpenCode ACP release asset."""

from __future__ import annotations

import argparse
import os
import tarfile
import tempfile
from dataclasses import dataclass
from pathlib import Path

if __package__:
    from .build_codex_runner import build_launcher, validate_static_elf
    from .runner_asset import (
        RUNNER_BASE_IMAGE,
        copy_verified_asset,
        extract_executable,
        validate_elf_architecture,
        write_docker_context,
    )
else:
    from build_codex_runner import build_launcher, validate_static_elf
    from runner_asset import (
        RUNNER_BASE_IMAGE,
        copy_verified_asset,
        extract_executable,
        validate_elf_architecture,
        write_docker_context,
    )

VERSION = "1.19.6"


@dataclass(frozen=True)
class ReleaseAsset:
    arch: str
    go_arch: str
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
        "amd64",
        62,
        79_862_500,
        "47734e08968b30cc22a0bffb6d9feeed76ad4aa743213a12122040392d09a057",
    ),
    "linux/arm64": ReleaseAsset(
        "arm64",
        "arm64",
        183,
        78_729_407,
        "5b68c1f4c5e75b4134e664cc8f36d634d64208d4fcfe5bcf3b48bab699c2dbac",
    ),
}

_DOCKERFILE = f"""FROM {RUNNER_BASE_IMAGE}
LABEL org.opencontainers.image.version="{VERSION}" \\
      org.opencontainers.image.source="https://github.com/anomalyco/opencode"
COPY --chmod=0555 opencode sakura-provider-launcher /usr/local/bin/
ENV HOME=/home/agent XDG_CONFIG_HOME=/home/agent/.config \\
    XDG_DATA_HOME=/home/agent/.local/share XDG_STATE_HOME=/home/agent/.local/state \\
    XDG_CACHE_HOME=/home/agent/.cache OPENCODE_DISABLE_AUTOUPDATE=1 \\
    OPENCODE_DISABLE_LSP_DOWNLOAD=1
WORKDIR /workspace
USER 65532:65532
ENTRYPOINT ["/usr/local/bin/opencode", "acp"]
""".encode()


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
        launcher = private / "sakura-provider-launcher"
        context = private / "context.tar"
        copy_verified_asset(source, verified, release)
        extract_executable(verified, executable, release)
        validate_elf_architecture(executable, release.elf_machine)
        build_launcher(launcher, release.go_arch, private)
        validate_static_elf(launcher, release.elf_machine)
        write_docker_context(
            context,
            _DOCKERFILE,
            executable,
            "opencode",
            additional_executables=(("sakura-provider-launcher", launcher),),
        )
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
