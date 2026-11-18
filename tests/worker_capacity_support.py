"""Explicit capacity boundary for existing isolated Worker unit tests.

These tests mock their persistence/runtime already. New service capacity and
Worker integration tests instead exercise the real database lease implementation.
"""

import asyncio
from contextlib import asynccontextmanager


def install_unit_worker_capacity(monkeypatch):
    from backend.workers import agent_team_worker, issue_worker, review_worker

    @asynccontextmanager
    async def scope(feature, cancel_event=None):
        if cancel_event is not None and cancel_event.is_set():
            raise asyncio.CancelledError
        yield

    for worker in (agent_team_worker, issue_worker, review_worker):
        monkeypatch.setattr(worker, "service_execution_scope", scope)
