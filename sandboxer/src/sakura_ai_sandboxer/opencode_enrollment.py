"""Deployment proof for a pinned OpenCode image and initialization-only lane."""

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

from .codex_enrollment import (
    _DIGEST,
    _IDENTITY_FIELDS,
    EnrollmentUnavailable,
    _load_protected_manifest,
    _strict_object,
    _validate_process_identities,
)
from .managed_protocol import OPENCODE_VERSION

OPENCODE_MANIFEST_NAME = "opencode-enrollment.json"
OPENCODE_ENROLLMENT_SCHEMA = "sakura-opencode-acp-v1"


@dataclass(frozen=True, slots=True)
class OpenCodeEnrollment:
    root: Path
    image_digest: str
    app_uid: int
    app_gid: int
    daemon_uid: int
    daemon_gid: int
    socket_group: int
    identity: tuple[int, int, int, int]
    content_digest: bytes

    def current(self) -> bool:
        try:
            return load_opencode_enrollment(self.root) == self
        except EnrollmentUnavailable:
            return False


def _opencode_fields(raw: bytes) -> dict:
    values = json.loads(raw, object_pairs_hook=_strict_object)
    if (
        not isinstance(values, dict)
        or set(values) != {"schema", "release", "image_digest", *_IDENTITY_FIELDS}
        or values["schema"] != OPENCODE_ENROLLMENT_SCHEMA
        or values["release"] != OPENCODE_VERSION
        or not isinstance(values["image_digest"], str)
        or not _DIGEST.fullmatch(values["image_digest"])
    ):
        raise ValueError("OpenCode enrollment identity is invalid")
    _validate_process_identities(values)
    return values


def load_opencode_enrollment(root: Path) -> OpenCodeEnrollment | None:
    try:
        protected = _load_protected_manifest(root, OPENCODE_MANIFEST_NAME)
        if protected is None:
            return None
        raw, group, identity = protected
        values = _opencode_fields(raw)
        if values["socket_group"] != group:
            raise ValueError("Enrollment socket group is not protected")
        return OpenCodeEnrollment(
            root,
            values["image_digest"],
            *(values[key] for key in _IDENTITY_FIELDS),
            identity,
            hashlib.sha256(raw).digest(),
        )
    except OSError, ValueError, TypeError, RecursionError:
        raise EnrollmentUnavailable("OpenCode enrollment is unavailable") from None
