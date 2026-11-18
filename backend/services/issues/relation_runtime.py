"""Cooperative cancellation shared by Issue and PR relation work."""

from backend.core.ai_protocol.errors import ReviewCancelledError


def check_relation_boundary(cancel_event=None):
    """Stop when the caller requests cancellation."""
    if cancel_event is not None and cancel_event.is_set():
        raise ReviewCancelledError()
