"""Deployment proof for a pinned OpenCode image and its metered ACP profile."""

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

OPENCODE_VERSION = "1.19.6"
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
    model_id: str | None = None

    @property
    def authority_root(self) -> Path:
        return self.root / "opencode-authority"

    def admits(self, *, image_digest: str, model_id: str) -> bool:
        return (
            self.model_id is not None
            and self.image_digest == image_digest
            and self.model_id == model_id
            and self.current()
        )

    def current(self) -> bool:
        try:
            return load_opencode_enrollment(self.root) == self
        except EnrollmentUnavailable:
            return False


def _opencode_fields(raw: bytes) -> dict:
    values = json.loads(raw, object_pairs_hook=_strict_object)
    required = {"schema", "release", "image_digest", *_IDENTITY_FIELDS}
    if (
        not isinstance(values, dict)
        or not required <= values.keys() <= required | {"model_id"}
        or values["schema"] != OPENCODE_ENROLLMENT_SCHEMA
        or values["release"] != OPENCODE_VERSION
        or not isinstance(values["image_digest"], str)
        or not is_immutable_image_reference(values["image_digest"])
    ):
        raise ValueError("OpenCode enrollment identity is invalid")
    if "model_id" in values:
        model = values["model_id"]
        if (
            not isinstance(model, str)
            or not 1 <= len(model) <= 255
            or model.strip() != model
            or not model.isprintable()
        ):
            raise ValueError("OpenCode enrollment model is invalid")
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
            model_id=values.get("model_id"),
        )
    except OSError, ValueError, TypeError, RecursionError:
        raise EnrollmentUnavailable("OpenCode enrollment is unavailable") from None
