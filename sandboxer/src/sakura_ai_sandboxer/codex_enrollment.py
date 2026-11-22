"""Shared deployment-owned enrollment admission for the offline Codex text lane."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import sys
from dataclasses import dataclass
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from .codex_approvals import CodexApprovalMode
from .image_reference import is_immutable_image_reference

MANIFEST_NAME = "codex-enrollment.json"
AUTHORITY_DIRECTORY = "codex-authority"
ENROLLMENT_SCHEMA = "sakura-codex-text-v1"
WORKSPACE_IMAGE_SCHEMA = "sakura-codex-workspace-v1"
WORKSPACE_EXEC_IMAGE_SCHEMA = "sakura-codex-workspace-exec-v1"
EXECUTOR_IMAGE_SCHEMA = "sakura-codex-executor-v1"
PINNED_RELEASE = "0.170.0"
RELEASE_LABEL = "ai.sakura.codex.release"
SCHEMA_LABEL = "ai.sakura.codex.schema"
_MAX_BYTES = 2048
_MODEL_ID = re.compile(r"[A-Za-z0-9_.-]{1,128}")
_FIELDS = {
    "schema",
    "release",
    "image_digest",
    "model_id",
    "app_uid",
    "app_gid",
    "daemon_uid",
    "daemon_gid",
    "socket_group",
}
_IDENTITY_FIELDS = ("app_uid", "app_gid", "daemon_uid", "daemon_gid", "socket_group")


def codex_provider_call_id(
    task_id: int, execution_round: int, session_id: str, *, continuation: bool = False
) -> str:
    """Name an App-owned slot independently of any guest identifier."""
    scope = f"sakura:codex-call:{task_id}:{execution_round}:{session_id}"
    if continuation:
        scope += ":tool-continuation"
    return uuid5(NAMESPACE_URL, scope).hex


def codex_chat_provider_call_id(
    conversation_id: str, turn_id: str, session_id: str, *, continuation: bool = False
) -> str:
    scope = f"sakura:codex-chat-call:{conversation_id}:{turn_id}:{session_id}"
    if continuation:
        scope += ":tool-continuation"
    return uuid5(NAMESPACE_URL, scope).hex


class EnrollmentUnavailable(RuntimeError):
    """The optional text lane has no valid deployment authorization."""


@dataclass(frozen=True, slots=True)
class CodexEnrollment:
    root: Path
    image_digest: str
    model_id: str
    app_uid: int
    app_gid: int
    daemon_uid: int
    daemon_gid: int
    socket_group: int
    identity: tuple[int, int, int, int]
    content_digest: bytes
    read_tools: bool = False
    chat_read_tools: bool = False
    workspace_modes: frozenset[CodexApprovalMode] = frozenset()
    executor_image_digest: str | None = None

    @property
    def authority_root(self) -> Path:
        return self.root / AUTHORITY_DIRECTORY

    def current(self) -> bool:
        try:
            return load_codex_enrollment(self.root) == self
        except EnrollmentUnavailable:
            return False

    def admits(
        self,
        *,
        image_digest: object,
        model_id: object,
        read_tool_requested: bool = False,
        chat_requested: bool = False,
        workspace_mode: object = None,
    ) -> bool:
        return (
            image_digest == self.image_digest
            and model_id == self.model_id
            and (not read_tool_requested or self.read_tools)
            and (not chat_requested or (read_tool_requested and self.chat_read_tools))
            and (
                workspace_mode is None
                or (
                    isinstance(workspace_mode, str)
                    and workspace_mode in self.workspace_modes
                    and not (read_tool_requested or chat_requested)
                )
            )
            and self.current()
        )


def _strict_object(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("Duplicate manifest key")
    return value


def _enrollment_fields(raw: bytes) -> dict:
    values = json.loads(raw, object_pairs_hook=_strict_object)
    if (
        not isinstance(values, dict)
        or set(values)
        - {"read_tools", "chat_read_tools", "workspace_modes", "executor_image_digest"}
        != _FIELDS
    ):
        raise ValueError("Enrollment schema does not match")
    modes = values.get("workspace_modes", [])
    executor = values.get("executor_image_digest")
    if (
        values["schema"] != ENROLLMENT_SCHEMA
        or values["release"] != PINNED_RELEASE
        or not isinstance(values["image_digest"], str)
        or not is_immutable_image_reference(values["image_digest"])
        or not isinstance(values["model_id"], str)
        or not _MODEL_ID.fullmatch(values["model_id"])
        or type(values.get("read_tools", False)) is not bool
        or type(values.get("chat_read_tools", False)) is not bool
        or (
            values.get("chat_read_tools", False) and not values.get("read_tools", False)
        )
        or not isinstance(modes, list)
        or len(modes) > len(CodexApprovalMode)
        or not all(
            isinstance(mode, str) and mode in CodexApprovalMode for mode in modes
        )
        or len(set(modes)) != len(modes)
        or (
            "executor_image_digest" in values
            and (
                not modes
                or not isinstance(executor, str)
                or not is_immutable_image_reference(executor)
                or executor == values["image_digest"]
            )
        )
    ):
        raise ValueError("Enrollment runtime identity is invalid")
    _validate_process_identities(values)
    return values


def _validate_process_identities(values: dict) -> None:
    for key in _IDENTITY_FIELDS:
        if (
            type(values[key]) is not int
            or not 0 <= values[key] <= 2**31 - 1
            or values[key] == 65532
        ):
            raise ValueError("Enrollment process identity is invalid")
    if values["daemon_uid"] != 0 or values["socket_group"] in {0, 9472}:
        raise ValueError("Enrollment control identity is invalid")


def _load_protected_manifest(
    root: Path, filename: str
) -> tuple[bytes, int, tuple[int, int, int, int]] | None:
    manifest = root / filename
    try:
        manifest.lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise EnrollmentUnavailable("Runtime enrollment is unavailable") from exc
    try:
        if (
            sys.platform != "linux"
            or not root.is_absolute()
            or root.resolve(strict=True) != root
        ):
            raise ValueError("Enrollment root is outside the Linux deployment boundary")
        for ancestor in root.parents:
            metadata = ancestor.lstat()
            if (
                not stat.S_ISDIR(metadata.st_mode)
                or metadata.st_uid != 0
                or (metadata.st_mode & 0o022 and not metadata.st_mode & stat.S_ISVTX)
            ):
                raise ValueError("Enrollment parent is not protected")
        directory = root.lstat()
        if (
            not stat.S_ISDIR(directory.st_mode)
            or directory.st_uid != 0
            or stat.S_IMODE(directory.st_mode) != 0o750
        ):
            raise ValueError("Enrollment root is not protected")
        flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK
        fd = os.open(manifest, flags)
        with os.fdopen(fd, "rb") as handle:
            metadata = os.fstat(handle.fileno())
            if (
                not stat.S_ISREG(metadata.st_mode)
                or metadata.st_uid != 0
                or stat.S_IMODE(metadata.st_mode) != 0o640
                or metadata.st_gid != directory.st_gid
            ):
                raise ValueError("Enrollment file is not protected")
            raw = handle.read(_MAX_BYTES + 1)
        if len(raw) > _MAX_BYTES:
            raise ValueError("Enrollment file is too large")
        if not os.path.samestat(metadata, manifest.lstat()) or not os.path.samestat(
            directory, root.lstat()
        ):
            raise ValueError("Enrollment identity changed")
        return (
            raw,
            directory.st_gid,
            (directory.st_dev, directory.st_ino, metadata.st_dev, metadata.st_ino),
        )
    except OSError, ValueError, TypeError, RecursionError:
        raise EnrollmentUnavailable("Runtime enrollment is unavailable") from None


def load_codex_enrollment(root: Path) -> CodexEnrollment | None:
    """Read the one fixed manifest, pin its identity and fail closed on drift."""
    try:
        protected = _load_protected_manifest(root, MANIFEST_NAME)
        if protected is None:
            return None
        raw, group, identity = protected
        values = _enrollment_fields(raw)
        if values["socket_group"] != group:
            raise ValueError("Enrollment socket group is not protected")
        return CodexEnrollment(
            root,
            values["image_digest"],
            values["model_id"],
            values["app_uid"],
            values["app_gid"],
            values["daemon_uid"],
            values["daemon_gid"],
            values["socket_group"],
            identity,
            hashlib.sha256(raw).digest(),
            read_tools=values.get("read_tools", False),
            chat_read_tools=values.get("chat_read_tools", False),
            workspace_modes=frozenset(
                CodexApprovalMode(mode) for mode in values.get("workspace_modes", [])
            ),
            executor_image_digest=values.get("executor_image_digest"),
        )
    except OSError, ValueError, TypeError, RecursionError:
        raise EnrollmentUnavailable("Codex enrollment is unavailable") from None
