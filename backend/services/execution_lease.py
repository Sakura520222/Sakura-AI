"""Keep an operation's fenced lease alive while it awaits external work."""

import asyncio
from collections.abc import Awaitable, Callable


class ExecutionLeaseLost(RuntimeError):
    """The operation lost its durable ownership or could not renew it."""


async def run_with_lease[T](
    operation: Callable[[], Awaitable[T]],
    renew: Callable[[], Awaitable[bool]],
    *,
    lease_seconds: float,
) -> T:
    stop = asyncio.Event()
    interval = lease_seconds / 3

    async def keep_alive() -> None:
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), interval)
            except TimeoutError:
                pass
            else:
                return
            try:
                # This bounds one database transaction, not the operation.
                async with asyncio.timeout(interval):
                    owned = await renew()
            except Exception as exc:
                raise ExecutionLeaseLost("Could not renew execution ownership") from exc
            if not owned:
                raise ExecutionLeaseLost("Execution ownership expired")

    async def run() -> T:
        return await operation()

    heartbeat = asyncio.create_task(keep_alive())
    worker = asyncio.create_task(run())
    try:
        done, _ = await asyncio.wait(
            {worker, heartbeat}, return_when=asyncio.FIRST_COMPLETED
        )
        if heartbeat in done:
            await heartbeat
        return await worker
    finally:
        stop.set()
        if not worker.done():
            worker.cancel()
        await asyncio.gather(heartbeat, worker, return_exceptions=True)
