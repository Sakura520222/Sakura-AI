"""Shared content validation and retrieval rules for durable memory."""

import hashlib
import re
from typing import Annotated, Literal

from pydantic import StringConstraints
from sqlalchemy import or_

from backend.core.time_service import now_utc

MemoryContent = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2_000)
]
MemoryDecision = Literal["candidate", "verified", "deleted"]


def memory_fingerprint(content: str) -> str:
    normalized = " ".join(content.casefold().split())
    return hashlib.sha256(normalized.encode()).hexdigest()


def memory_search_terms(query: str) -> tuple[str, ...]:
    return tuple(sorted(set(re.findall(r"[\w.-]{2,40}", query[:500].casefold())))[:12])


def active_verified(model):
    return (
        model.status == "verified",
        or_(model.expires_at.is_(None), model.expires_at > now_utc()),
    )
