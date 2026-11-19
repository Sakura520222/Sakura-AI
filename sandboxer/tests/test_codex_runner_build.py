"""Offline builder tests use synthetic ELF bytes and never launch a runner."""

import hashlib
import io
import struct
import tarfile
from dataclasses import replace

import pytest

from sandboxer.scripts import build_codex_runner as builder


def elf(arch=62, interpreter=False):
    data = bytearray(1_000_000)
    data[:7] = b"\x7fELF\x02\x01\x01"
    struct.pack_into("<HHI", data, 16, 2, arch, 1)
    struct.pack_into("<Q", data, 32, 64)
    struct.pack_into("<HH", data, 54, 56, 1)
    struct.pack_into("<I", data, 64, 3 if interpreter else 1)
    return bytes(data)


def fixture_asset(path, release, *, content=None, symlink=False, escape=False):
    with tarfile.open(path, "w:gz") as archive:
        target = tarfile.TarInfo(release.executable)
        if symlink:
            target.type = tarfile.SYMTYPE
            target.linkname = "/etc/passwd"
            archive.addfile(target)
        else:
            if content is None:
                content = elf(release.elf_machine)
            target.size = len(content)
            archive.addfile(target, io.BytesIO(content))
        if escape:
            invalid = tarfile.TarInfo("../escaped")
            invalid.size = 1
            archive.addfile(invalid, io.BytesIO(b"x"))
    raw = path.read_bytes()
    return replace(release, size=len(raw), sha256=hashlib.sha256(raw).hexdigest())


def test_digest_mismatch_cannot_reach_launcher_or_create_artifact(
    tmp_path, monkeypatch
):
    asset = tmp_path / "asset.tar.gz"
    release = fixture_asset(asset, builder.ASSETS["linux/amd64"])
    monkeypatch.setattr(
        builder,
        "build_launcher",
        lambda *_: pytest.fail("unverified asset ran builder"),
    )
    raw = bytearray(asset.read_bytes())
    raw[-1] ^= 1
    asset.write_bytes(raw)
    output = tmp_path / "rootfs.tar"
    with pytest.raises(ValueError, match="SHA256"):
        builder.build_runner(asset, output, release)
    assert not output.exists()


@pytest.mark.parametrize(
    ("kind", "message"),
    [("symlink", "expected regular"), ("interpreter", "static"), ("machine", "target")],
)
def test_archive_and_elf_identity_checked_before_go_build(
    tmp_path, monkeypatch, kind, message
):
    asset = tmp_path / "asset.tar.gz"
    release = fixture_asset(
        asset,
        builder.ASSETS["linux/amd64"],
        content=elf(
            183 if kind == "machine" else 62, interpreter=kind == "interpreter"
        ),
        symlink=kind == "symlink",
    )
    monkeypatch.setattr(
        builder, "build_launcher", lambda *_: pytest.fail("wrong ELF reached build")
    )
    output = tmp_path / "rootfs.tar"
    with pytest.raises(ValueError, match=message):
        builder.build_runner(asset, output, release)
    assert not output.exists()


def test_build_emits_only_expected_rootfs_content_and_rejects_overwrite(
    tmp_path, monkeypatch
):
    asset = tmp_path / "asset.tar.gz"
    release = fixture_asset(asset, builder.ASSETS["linux/arm64"], escape=True)
    monkeypatch.setattr(
        builder,
        "build_launcher",
        lambda path, _go_arch, _private: path.write_bytes(elf(release.elf_machine)),
    )
    output = tmp_path / "rootfs.tar"
    builder.build_runner(asset, output, release)
    with tarfile.open(output) as archive:
        assert {member.name for member in archive if member.isfile()} == {
            "etc/group",
            "etc/passwd",
            "usr/local/bin/codex",
            "usr/local/bin/sakura-provider-launcher",
        }
        assert archive.getmember("usr/local/bin/codex").mode == 0o555
        assert archive.getmember("home/agent").isdir()
        assert not any(member.issym() or ".." in member.name for member in archive)
    assert not (tmp_path / "escaped").exists()
    with pytest.raises(ValueError, match="already|existing"):
        builder.build_runner(asset, output, release)
