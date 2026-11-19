"""Protected host enrollment for the official Claude SDK initialization probe."""

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

from .codex_enrollment import (
    _IDENTITY_FIELDS,
    EnrollmentUnavailable,
    _load_protected_manifest,
    _strict_object,
    _validate_process_identities,
)
from .image_reference import is_immutable_image_reference

CLAUDE_MANIFEST_NAME = "claude-enrollment.json"
CLAUDE_ENROLLMENT_SCHEMA = "sakura-claude-code-init-v1"
CLAUDE_BACKEND = "claude_code_init"
CLAUDE_SDK_VERSION = "0.2.185"
CLAUDE_CLI_VERSION = "2.1.328"
CLAUDE_INIT_ID = "sakura_initialize"


@dataclass(frozen=True, slots=True)
class ClaudeEnrollment:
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
            return load_claude_enrollment(self.root) == self
        except EnrollmentUnavailable:
            return False


def _claude_fields(raw: bytes) -> dict:
    values = json.loads(raw, object_pairs_hook=_strict_object)
    if (
        not isinstance(values, dict)
        or values.keys() != {"schema", "release", "image_digest", *_IDENTITY_FIELDS}
        or values["schema"] != CLAUDE_ENROLLMENT_SCHEMA
        or values["release"] != CLAUDE_SDK_VERSION
        or not isinstance(values["image_digest"], str)
        or not is_immutable_image_reference(values["image_digest"])
    ):
        raise ValueError("Claude Code initialization enrollment is invalid")
    _validate_process_identities(values)
    return values


def load_claude_enrollment(root: Path) -> ClaudeEnrollment | None:
    try:
        protected = _load_protected_manifest(root, CLAUDE_MANIFEST_NAME)
        if protected is None:
            return None
        raw, group, identity = protected
        values = _claude_fields(raw)
        if values["socket_group"] != group:
            raise ValueError("Enrollment socket group is not protected")
        return ClaudeEnrollment(
            root,
            values["image_digest"],
            *(values[key] for key in _IDENTITY_FIELDS),
            identity,
            hashlib.sha256(raw).digest(),
        )
    except OSError, ValueError, TypeError, RecursionError:
        raise EnrollmentUnavailable("Claude Code enrollment is unavailable") from None
