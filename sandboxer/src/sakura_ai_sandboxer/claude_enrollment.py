"""Protected host enrollment for the pinned Claude Code image and model."""

import hashlib
import json
import re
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
CLAUDE_METERED_ENROLLMENT_SCHEMA = "sakura-claude-code-metered-v1"
CLAUDE_BACKEND = "claude_code_init"
CLAUDE_SDK_VERSION = "0.2.185"
CLAUDE_CLI_VERSION = "2.1.328"
CLAUDE_INIT_ID = "sakura_initialize"
CLAUDE_MODEL_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,254}$"
CLAUDE_SESSION_PATTERN = (
    r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
)


def claude_provider_call_id(carrier: str, request_id: str) -> str:
    return hashlib.sha256(f"sakura:claude:{carrier}:{request_id}".encode()).hexdigest()[:32]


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
    model_id: str | None = None

    @property
    def authority_root(self) -> Path:
        return self.root / "claude-authority"

    def admits(self, *, image_digest: str, model_id: str) -> bool:
        return (
            self.model_id is not None
            and self.image_digest == image_digest
            and self.model_id == model_id
            and self.current()
        )

    def current(self) -> bool:
        try:
            return load_claude_enrollment(self.root) == self
        except EnrollmentUnavailable:
            return False


def _claude_fields(raw: bytes) -> dict:
    values = json.loads(raw, object_pairs_hook=_strict_object)
    if not isinstance(values, dict):
        raise ValueError("Claude Code enrollment identity is invalid")
    schema = values.get("schema")
    required = {"schema", "release", "image_digest", *_IDENTITY_FIELDS}
    if schema == CLAUDE_METERED_ENROLLMENT_SCHEMA:
        required.add("model_id")
    if (
        values.keys() != required
        or schema not in (CLAUDE_ENROLLMENT_SCHEMA, CLAUDE_METERED_ENROLLMENT_SCHEMA)
        or values["release"] != CLAUDE_SDK_VERSION
        or not isinstance(values["image_digest"], str)
        or not is_immutable_image_reference(values["image_digest"])
    ):
        raise ValueError("Claude Code enrollment identity is invalid")
    if "model_id" in values and (
        not isinstance(values["model_id"], str)
        or not re.fullmatch(CLAUDE_MODEL_PATTERN, values["model_id"])
    ):
        raise ValueError("Claude Code enrollment model is invalid")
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
            model_id=values.get("model_id"),
        )
    except OSError, ValueError, TypeError, RecursionError:
        raise EnrollmentUnavailable("Claude Code enrollment is unavailable") from None
