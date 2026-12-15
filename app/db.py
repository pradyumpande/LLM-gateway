import asyncio

import asyncpg

# Errors that mean "the database is unreachable right now", not "the query is
# wrong": callers wait and retry (writers) or answer 503 (request path).
DB_UNAVAILABLE = (
    OSError,
    asyncio.TimeoutError,
    TimeoutError,
    asyncpg.exceptions.PostgresConnectionError,
    asyncpg.exceptions.InterfaceError,
    asyncpg.exceptions.CannotConnectNowError,
    asyncpg.exceptions.TooManyConnectionsError,
    asyncpg.exceptions.OperatorInterventionError,
)

_abandoned: set[asyncio.Task] = set()  # strong refs until their cleanup finishes


async def bounded(coro, timeout: float):
    """Await ``coro`` for at most ``timeout`` seconds, then raise TimeoutError.

    Unlike ``asyncio.wait_for`` this really returns on time. On a frozen
    database (connections hang rather than being refused), cancelling an
    asyncpg query makes asyncpg send a cancel request and wait for it, which
    also hangs; ``wait_for`` would wait for that too. Here the cancelled call
    finishes in the background instead of on the request path.
    """
    task = asyncio.ensure_future(coro)
    try:
        done, _ = await asyncio.wait({task}, timeout=timeout)
    except asyncio.CancelledError:  # the caller went away: don't leave it running
        task.cancel()
        _abandon(task)
        raise
    if done:
        return task.result()
    task.cancel()
    _abandon(task)
    raise TimeoutError(f"database call took longer than {timeout}s")


def _abandon(task: asyncio.Task) -> None:
    _abandoned.add(task)
    task.add_done_callback(_reap)


def _reap(task: asyncio.Task) -> None:
    _abandoned.discard(task)
    if not task.cancelled():
        task.exception()  # mark as retrieved: no "exception was never retrieved"


async def create_pool(dsn: str, *, max_size: int = 10, **kwargs) -> asyncpg.Pool:
    return await asyncpg.create_pool(dsn, min_size=1, max_size=max_size, **kwargs)


async def create_log_pool(dsn: str, max_size: int) -> asyncpg.Pool:
    """Small pool used only by background writers, so a slow log insert can
    never starve the request path (auth, budget) of connections."""
    return await create_pool(dsn, max_size=max_size, command_timeout=20)
