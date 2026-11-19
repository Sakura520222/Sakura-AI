"""Test the OpenCode artifact recipe without downloading or running a CLI."""

import tarfile

import pytest

from sandboxer.scripts import build_opencode_runner as builder
from sandboxer.tests.test_codex_runner_build import elf, fixture_asset


@pytest.mark.parametrize("platform", ["linux/amd64", "linux/arm64"])
def test_stages_only_fixed_build_recipe_and_verified_binaries(
    tmp_path, platform, monkeypatch
):
    source = tmp_path / "release.tar.gz"
    output = tmp_path / "context.tar"
    release = fixture_asset(source, builder.ASSETS[platform])

    def build(output, arch, _private):
        assert arch == platform.removeprefix("linux/")
        output.write_bytes(elf(release.elf_machine))

    monkeypatch.setattr(builder, "build_launcher", build)
    builder.stage_runner(source, output, release)

    with tarfile.open(output, "r:") as archive:
        assert archive.getnames() == [
            "Dockerfile",
            "opencode",
            "sakura-provider-launcher",
        ]
        assert archive.getmember("opencode").mode == 0o555
        assert archive.extractfile("opencode").read() == elf(release.elf_machine)
        assert archive.getmember("sakura-provider-launcher").mode == 0o555
        assert archive.extractfile("sakura-provider-launcher").read() == elf(
            release.elf_machine
        )
        recipe = archive.extractfile("Dockerfile").read().decode()
    assert "@sha256:" in recipe.splitlines()[0]
    assert "USER 65532:65532" in recipe
    assert 'ENTRYPOINT ["/usr/local/bin/opencode", "acp"]' in recipe
    assert "opencode sakura-provider-launcher /usr/local/bin/" in recipe

    previous = output.read_bytes()
    with pytest.raises(ValueError, match="existing runner"):
        builder.stage_runner(source, output, release)
    assert output.read_bytes() == previous


def test_rejects_untrusted_wrong_arch_and_nonregular_assets(tmp_path):
    release = builder.ASSETS["linux/amd64"]
    source = tmp_path / "release.tar.gz"
    output = tmp_path / "context.tar"

    tampered = fixture_asset(source, release)
    archive = source.read_bytes()
    source.write_bytes(archive[:-1] + bytes([archive[-1] ^ 1]))
    with pytest.raises(ValueError, match="SHA256"):
        builder.stage_runner(source, output, tampered)

    linked = fixture_asset(source, release, symlink=True)
    with pytest.raises(ValueError, match="expected regular"):
        builder.stage_runner(source, output, linked)

    wrong_arch = fixture_asset(source, release, content=elf(183))
    with pytest.raises(ValueError, match="target architecture"):
        builder.stage_runner(source, output, wrong_arch)
    assert not output.exists()
