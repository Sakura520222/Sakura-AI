"""Immutable Docker image reference validation shared by the App and daemon."""

import re

_SHA256 = re.compile(r"sha256:[0-9a-f]{64}")
_REPOSITORY = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*(?:/[A-Za-z0-9][A-Za-z0-9._-]*)*")
_PORT = re.compile(r"[0-9]{1,5}")


def is_immutable_image_reference(
    value: object, *, require_repository: bool = False
) -> bool:
    if not isinstance(value, str) or len(value) > 326:
        return False
    repository, marker, digest = value.partition("@")
    if not marker:
        return not require_repository and _SHA256.fullmatch(value) is not None
    if _SHA256.fullmatch(digest) is None:
        return False
    if ":" in repository:
        endpoint, slash, path = repository.partition("/")
        hostname, colon, port = endpoint.partition(":")
        if (
            not slash
            or not colon
            or not _PORT.fullmatch(port)
            or not 0 < int(port) <= 65535
        ):
            return False
        repository = f"{hostname}/{path}"
    return _REPOSITORY.fullmatch(repository) is not None
