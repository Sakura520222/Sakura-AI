"""Verify the isolated Claude Code artifact recipe with synthetic wheels."""

import hashlib
import stat
import tarfile
from dataclasses import replace
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

import pytest

from sandboxer.scripts import build_claude_runner as builder
from sandboxer.tests.test_codex_runner_build import elf


def wheel(path, release, *, mode=stat.S_IFREG, machine=None):
    data = elf(release.elf_machine if machine is None else machine)
    info = ZipInfo(release.executable)
    info.external_attr = (mode | 0o755) << 16
    info.compress_type = ZIP_DEFLATED
    with ZipFile(path, "w") as archive:
        archive.writestr(info, data)
    raw = path.read_bytes()
    return replace(release, size=len(raw), sha256=hashlib.sha256(raw).hexdigest())


@pytest.mark.parametrize("platform", ["linux/amd64", "linux/arm64"])
def test_stages_verified_cli_with_fixed_user_and_base(tmp_path, platform, monkeypatch):
    source = tmp_path / "sdk.whl"
    artifact = tmp_path / "context.tar"
    release = wheel(source, builder.WHEELS[platform])

    def build(launcher, arch, _private):
        assert arch == platform.removeprefix("linux/")
        launcher.write_bytes(elf(release.elf_machine))

    monkeypatch.setattr(builder, "build_launcher", build)
    builder.stage_runner(source, artifact, release)
    with tarfile.open(artifact) as package:
        assert package.getnames() == ["Dockerfile", "claude", "sakura-provider-launcher"]
        assert package.getmember("claude").mode == 0o555
        assert package.extractfile("claude").read() == elf(release.elf_machine)
        assert package.getmember("sakura-provider-launcher").mode == 0o555
        assert package.extractfile("sakura-provider-launcher").read() == elf(
            release.elf_machine
        )
        recipe = package.extractfile("Dockerfile").read().decode()
    assert "@sha256:" in recipe.splitlines()[0]
    assert "USER 65532:65532" in recipe
    assert 'ENTRYPOINT ["/usr/local/bin/claude"]' in recipe

    with pytest.raises(ValueError, match="existing runner"):
        builder.stage_runner(source, artifact, release)


def test_rejects_digest_architecture_and_nonregular_zip_entry(tmp_path):
    source = tmp_path / "sdk.whl"
    artifact = tmp_path / "context.tar"
    actual = builder.WHEELS["linux/amd64"]

    release = wheel(source, actual)
    source.write_bytes(b"unexpected")
    with pytest.raises(ValueError, match="SHA256"):
        builder.stage_runner(source, artifact, release)

    release = wheel(source, actual, mode=stat.S_IFLNK)
    with pytest.raises(ValueError, match="regular bundled"):
        builder.stage_runner(source, artifact, release)

    release = wheel(source, actual, machine=183)
    with pytest.raises(ValueError, match="target architecture"):
        builder.stage_runner(source, artifact, release)
    assert not artifact.exists()
