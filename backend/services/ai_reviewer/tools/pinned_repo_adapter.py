"""Read committed regular files from one local Git object tree."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from collections import defaultdict
from dataclasses import dataclass
from pathlib import PurePosixPath
from threading import Timer
from types import SimpleNamespace

_OBJECT_ID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_MAX_BLOB_BYTES = 4 * 1024 * 1024


@dataclass(frozen=True)
class _Entry:
    repo: PinnedRepoAdapter
    path: str
    kind: str
    object_id: str
    size: int

    @property
    def name(self) -> str:
        return self.path.rsplit("/", 1)[-1]

    @property
    def type(self) -> str:
        return "dir" if self.kind == "tree" else "file"

    @property
    def decoded_content(self) -> bytes:
        if self.kind != "blob" or self.size > _MAX_BLOB_BYTES:
            raise ValueError("The snapshot entry is not a readable regular file")
        return self.repo._git("cat-file", "blob", self.object_id)


def _safe_path(path: str) -> str:
    path = path.replace("\\", "/").strip("/")
    if path in {"", "."}:
        return ""
    if any(
        part.casefold() in {"", ".", "..", ".git"} for part in path.split("/")
    ) or any(ord(char) < 32 or ord(char) == 127 for char in path):
        raise ValueError("Path is outside the scan's committed file scope")
    return path


class PinnedRepoAdapter:
    """The file API used by a scan. GitHub credentials never reach Git."""

    def __init__(
        self,
        repo_path: str,
        full_name: str,
        commit_sha: str,
        *,
        verified_diff_base_sha: str | None = None,
    ) -> None:
        if not isinstance(commit_sha, str) or not _OBJECT_ID.fullmatch(commit_sha):
            raise ValueError("Repository scan requires a verified local commit SHA")
        self.repo_path = repo_path
        self.full_name = full_name
        self.default_branch = self.commit_sha = commit_sha
        self.verified_diff_base_sha = verified_diff_base_sha
        self._executable = shutil.which("git")
        if self._executable is None:
            raise RuntimeError("Git is unavailable for local scan evidence")
        self._entries = {}
        self._children = defaultdict(list)
        records = self._git("ls-tree", "-r", "-t", "-l", "-z", self.commit_sha).split(
            b"\x00"
        )
        for record in records:
            if not record:
                continue
            header, path = record.split(b"\t", 1)
            mode, kind, object_id, size = header.decode("ascii").split()
            if mode not in {"040000", "100644", "100755"} or not _OBJECT_ID.fullmatch(
                object_id
            ):
                continue
            try:
                name = _safe_path(path.decode("utf-8"))
            except ValueError:
                continue
            if not name:
                continue
            entry = _Entry(self, name, kind, object_id, 0 if size == "-" else int(size))
            self._entries[name] = entry
            parent = PurePosixPath(name).parent.as_posix()
            self._children["" if parent == "." else parent].append(entry)

    def _git(self, *args: str, max_output_bytes: int | None = None) -> bytes:
        argv = [
            self._executable,
            "--no-replace-objects",
            "-c",
            "protocol.allow=never",
            *args,
        ]
        env = {
            key: os.environ[key]
            for key in ("SystemRoot", "WINDIR")
            if key in os.environ
        } | {
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_NO_LAZY_FETCH": "1",
            "GIT_ALLOW_PROTOCOL": "",
        }
        if max_output_bytes is not None:
            with subprocess.Popen(
                argv,
                cwd=self.repo_path,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            ) as process:
                timeout = Timer(15, process.kill)
                timeout.daemon = True
                timeout.start()
                try:
                    output = process.stdout.read(max_output_bytes + 1)
                    if len(output) > max_output_bytes:
                        raise OverflowError("Local Git diff exceeded its output limit")
                    if process.wait():
                        raise RuntimeError("Local Git snapshot object is unavailable")
                    return output
                finally:
                    timeout.cancel()
                    if process.poll() is None:
                        process.kill()
        result = subprocess.run(
            argv,
            cwd=self.repo_path,
            env=env,
            capture_output=True,
            timeout=15,
            check=False,
        )
        if result.returncode:
            raise RuntimeError("Local Git snapshot object is unavailable")
        return result.stdout

    def _check_ref(self, ref: str | None) -> None:
        if ref not in {None, "HEAD", self.commit_sha}:
            raise ValueError("Repository scans only admit the selected commit")

    def get_contents(self, path: str, ref: str | None = None):
        self._check_ref(ref)
        path = _safe_path(path)
        if not path:
            return self._children[""]
        entry = self._entries.get(path)
        if entry is None:
            raise FileNotFoundError("Path is absent from the selected commit")
        return entry if entry.kind == "blob" else self._children[path]

    def get_git_tree(self, sha: str | None = None, recursive: bool = False):
        self._check_ref(sha)
        entries = self._entries.values() if recursive else self._children[""]
        return SimpleNamespace(
            tree=[
                SimpleNamespace(path=entry.path, type=entry.kind) for entry in entries
            ]
        )
