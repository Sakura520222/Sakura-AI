import asyncio
from unittest.mock import AsyncMock

import pytest

from backend.services.execution_lease import ExecutionLeaseLost, run_with_lease


@pytest.mark.asyncio
async def test_active_work_survives_multiple_lease_intervals():
    renewed = 0
    finished = asyncio.Event()

    async def renew():
        nonlocal renewed
        renewed += 1
        if renewed == 5:
            finished.set()
        return True

    async def process():
        await finished.wait()
        return "completed"

    assert (
        await asyncio.wait_for(run_with_lease(process, renew, lease_seconds=0.06), 3)
        == "completed"
    )
    assert renewed == 5


@pytest.mark.asyncio
async def test_lost_lease_cancels_in_flight_work():
    cancelled = asyncio.Event()

    async def process():
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    with pytest.raises(ExecutionLeaseLost):
        await asyncio.wait_for(
            run_with_lease(process, AsyncMock(return_value=False), lease_seconds=0.06),
            3,
        )
    assert cancelled.is_set()
