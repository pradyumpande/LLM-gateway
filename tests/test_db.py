"""app.db.bounded: a timeout returns on time even if cancellation is slow."""

import asyncio
import time

import pytest

from app.db import bounded


def test_bounded_returns_the_result():
    async def quick():
        return 42

    assert asyncio.run(bounded(quick(), 1)) == 42


def test_bounded_raises_errors_from_the_call():
    async def boom():
        raise ConnectionRefusedError("db down")

    with pytest.raises(ConnectionRefusedError):
        asyncio.run(bounded(boom(), 1))


def test_bounded_times_out_on_time_even_when_cancellation_hangs():
    """Like asyncpg on a frozen database: the cancelled call keeps waiting
    (its cancel request hangs too). wait_for would block on that."""
    async def stubborn(done):
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            await asyncio.sleep(0.5)  # slow cleanup, e.g. asyncpg's cancel request
            done.set()
            raise

    async def scenario():
        done = asyncio.Event()
        t = time.perf_counter()
        with pytest.raises(TimeoutError):
            await bounded(stubborn(done), 0.05)
        elapsed = time.perf_counter() - t
        await asyncio.wait_for(done.wait(), 2)  # the cleanup still finishes, in the background
        return elapsed

    assert asyncio.run(scenario()) < 0.3
