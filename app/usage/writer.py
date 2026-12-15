"""Write-behind base class shared by the usage log and the audit log.

Request handlers call ``put()``: O(1), never blocks, never raises. A single
background task drains the queue in batches and writes them to Postgres.

Failure handling:
  * database away (TRANSIENT errors): retry the same batch with exponential
    backoff + jitter, capped at 30 s. Meanwhile the queue keeps filling up to
    ``maxsize``; after that new records are dropped and counted, so memory is
    bounded by ``maxsize + batch_size``.
  * batch rejected (any other error, e.g. one bad row): retry row by row so a
    single "poisoned" record cannot take the whole batch down with it.
  * shutdown: ``stop()`` drains what it can within the timeout and counts the
    rest as ``lost``. Nothing disappears without being counted.
"""

import asyncio
import logging
import random
import time

from app.db import DB_UNAVAILABLE

log = logging.getLogger("gateway.writer")

_STOP = object()  # sentinel that wakes the worker at shutdown

TRANSIENT = DB_UNAVAILABLE  # the database is away: wait and retry

_POLL_S = 0.05
_MAX_BACKOFF_S = 30.0
_DROP_WARN_EVERY_S = 10.0


class BatchWriter:
    name = "writer"

    def __init__(self, pool, *, maxsize: int, batch_size: int, flush_interval_s: float):
        self.pool = pool
        self.batch_size = batch_size
        self.flush_interval_s = flush_interval_s
        self.q: asyncio.Queue = asyncio.Queue(maxsize=maxsize)
        self.written = self.dropped = self.failed_batches = self.poisoned = self.lost = 0
        self.in_flight = 0  # taken off the queue (being batched or written), not yet done
        self.healthy = True
        self._task: asyncio.Task | None = None
        self._stopping = False
        self._give_up_at: float | None = None
        self._last_drop_warn = 0.0

    # ---------- request path: O(1), never blocks, never raises ----------
    def put(self, item) -> bool:
        if self._stopping:
            self.lost += 1  # too late: the worker may already have exited
            return False
        try:
            self.q.put_nowait(item)
            return True
        except asyncio.QueueFull:
            self.dropped += 1
            now = time.monotonic()
            if now - self._last_drop_warn > _DROP_WARN_EVERY_S:
                self._last_drop_warn = now
                log.error("%s queue full: dropping records (dropped so far: %d)", self.name, self.dropped)
            return False

    # ---------- subclasses implement this ----------
    async def _write(self, conn, batch: list) -> None:
        raise NotImplementedError

    async def _write_one(self, conn, item) -> None:
        await self._write(conn, [item])

    # ---------- lifecycle ----------
    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name=f"{self.name}-writer")

    async def stop(self, timeout: float = 10.0) -> None:
        if self._task is None:
            return
        self._stopping = True
        self._give_up_at = time.monotonic() + timeout
        try:
            self.q.put_nowait(_STOP)  # wakes the worker if it waits on an empty queue
        except asyncio.QueueFull:
            pass  # queue is non-empty, so the worker will notice _stopping
        try:
            await asyncio.wait_for(self._task, timeout + 1)
        except asyncio.TimeoutError:  # wait_for cancelled the task
            log.error("%s writer did not finish in time", self.name)
        finally:
            self._task = None
        leftover = self._drain_leftover()
        if leftover:
            self.lost += leftover
            log.error("%s: %d records lost at shutdown", self.name, leftover)

    def _drain_leftover(self) -> int:
        count = 0
        while True:
            try:
                item = self.q.get_nowait()
            except asyncio.QueueEmpty:
                return count
            if item is not _STOP:
                count += 1

    def stats(self) -> dict:
        return {
            "queue_depth": self.q.qsize(),
            "in_flight": self.in_flight,
            "written": self.written,
            "dropped": self.dropped,
            "failed_batches": self.failed_batches,
            "poisoned": self.poisoned,
            "lost": self.lost,
            "healthy": self.healthy,
        }

    # ---------- background worker ----------
    async def _run(self) -> None:
        while True:
            if self._stopping and self.q.empty():
                return
            batch: list = []
            try:
                batch, saw_stop = await self._collect(batch)
                if batch:
                    await self._flush(batch)
                if saw_stop:
                    return
            except asyncio.CancelledError:
                self.lost += len(batch)  # count the in-flight batch, never swallow cancel
                raise
            except Exception:
                log.exception("%s writer loop error", self.name)
                await asyncio.sleep(1)
            finally:
                self.in_flight = 0

    async def _collect(self, batch: list) -> tuple[list, bool]:
        """Wait for one record, then gather more until the batch is full,
        the flush interval passes, or shutdown begins.

        Fills ``batch`` in place, so the caller can still count it if it is
        cancelled half way; ``in_flight`` follows it, so queue_depth + in_flight
        is everything not yet written.

        Uses get_nowait + a short poll instead of wait_for(queue.get()): on
        older Pythons wait_for could drop an item at the timeout boundary,
        and a lost log row is invisible.
        """
        first = await self.q.get()
        if first is _STOP:
            return batch, True
        batch.append(first)
        self.in_flight = 1
        saw_stop = False
        loop = asyncio.get_running_loop()
        end = loop.time() + self.flush_interval_s
        while len(batch) < self.batch_size:
            try:
                item = self.q.get_nowait()
            except asyncio.QueueEmpty:
                if self._stopping or loop.time() >= end:
                    break
                await asyncio.sleep(_POLL_S)
                continue
            if item is _STOP:
                saw_stop = True
                break
            batch.append(item)
            self.in_flight = len(batch)
        return batch, saw_stop

    async def _flush(self, batch: list) -> None:
        delay = 1.0
        while True:
            try:
                async with self.pool.acquire(timeout=5) as conn:
                    await self._write(conn, batch)
                self.written += len(batch)
                self.healthy = True
                return
            except TRANSIENT as exc:
                self.failed_batches += 1
                self.healthy = False
                if self._give_up_at is not None and time.monotonic() > self._give_up_at:
                    self.lost += len(batch)
                    log.error("%s: giving up on %d records at shutdown", self.name, len(batch))
                    return
                log.warning(
                    "%s write failed (%s); retry in ~%.0fs; queue=%d",
                    self.name, type(exc).__name__, delay, self.q.qsize(),
                )
                await asyncio.sleep(delay + random.uniform(0, delay / 2))
                delay = min(delay * 2, _MAX_BACKOFF_S)
            except Exception:
                log.exception("%s batch rejected by database; retrying row by row", self.name)
                await self._flush_rows(batch)
                return

    async def _flush_rows(self, batch: list) -> None:
        for i, item in enumerate(batch):
            try:
                async with self.pool.acquire(timeout=5) as conn:
                    await self._write_one(conn, item)
                self.written += 1
            except TRANSIENT:
                remaining = len(batch) - i
                self.lost += remaining
                log.error("%s: database went away mid-recovery; %d records lost", self.name, remaining)
                return
            except Exception:
                self.poisoned += 1
                log.error("%s dropped one bad record", self.name, exc_info=True)
