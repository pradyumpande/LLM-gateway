"""BatchWriter / UsageLogger tests. Fakes only: no database, no real backoff sleeps."""

import asyncio
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.usage import logger as usage_logger
from app.usage import writer as writer_module
from app.usage.logger import COLUMNS, INSERT_SQL, UsageLogger, UsageRecord
from app.usage.writer import BatchWriter

_real_sleep = asyncio.sleep


class FakeConn:
    def __init__(self):
        self.rows: list = []
        self.executed: list = []
        self.in_transaction = False

    @asynccontextmanager
    async def transaction(self):
        self.in_transaction = True
        snapshot = len(self.rows)
        try:
            yield
        except BaseException:
            del self.rows[snapshot:]  # rollback
            raise
        finally:
            self.in_transaction = False

    async def executemany(self, sql, rows, timeout=None):
        self.executed.append((sql, timeout))
        self.rows.extend(rows)

    async def execute(self, sql, *args):
        self.executed.append((sql, args))

    async def fetchval(self, sql, *args):
        return None


class FakePool:
    def __init__(self):
        self.conn = FakeConn()

    def acquire(self, timeout=None):
        @asynccontextmanager
        async def cm():
            yield self.conn

        return cm()


class RecordingWriter(BatchWriter):
    """Writes through FakeConn; `fail(batch)` may return an exception to raise."""

    name = "test"

    def __init__(self, fail=None, **kwargs):
        kwargs.setdefault("maxsize", 1_000)
        kwargs.setdefault("batch_size", 100)
        kwargs.setdefault("flush_interval_s", 0.1)
        super().__init__(FakePool(), **kwargs)
        self.flushes: list[list] = []
        self.fail = fail or (lambda batch: None)

    @property
    def rows(self):
        return self.pool.conn.rows

    async def _write(self, conn, batch):
        exc = self.fail(batch)
        if exc is not None:
            raise exc
        async with conn.transaction():
            await conn.executemany("INSERT", list(batch))
        self.flushes.append(list(batch))


@pytest.fixture
def no_backoff(monkeypatch):
    """Retry backoff sleeps become a bare yield to the event loop."""

    async def fast_sleep(_delay, *args, **kwargs):
        await _real_sleep(0)

    monkeypatch.setattr(writer_module.asyncio, "sleep", fast_sleep)


async def _wait_until(predicate, timeout=2.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition not reached in time")
        await _real_sleep(0.005)


# ------------------------------------------------------------- triggers


def test_batch_size_trigger_flushes_100_rows_at_once():
    async def scenario():
        w = RecordingWriter(batch_size=100)
        for i in range(100):
            w.put(i)
        w.start()
        await _wait_until(lambda: w.written == 100)
        await w.stop(1)
        return w

    w = run(scenario())
    assert len(w.flushes) == 1
    assert w.flushes[0] == list(range(100))


def test_time_trigger_flushes_a_small_batch_after_the_interval():
    async def scenario():
        w = RecordingWriter(flush_interval_s=0.1)
        w.start()
        start = time.monotonic()
        for i in range(3):
            w.put(i)
        await _wait_until(lambda: w.written == 3)
        elapsed = time.monotonic() - start
        await w.stop(1)
        return w, elapsed

    w, elapsed = run(scenario())
    assert w.flushes == [[0, 1, 2]]
    assert 0.08 <= elapsed < 0.5


# ------------------------------------------------------------- request path


def test_full_queue_drops_and_counts_without_raising():
    async def scenario():
        w = RecordingWriter(maxsize=5)  # worker not started
        return w, [w.put(i) for i in range(10)]

    w, accepted = run(scenario())
    assert accepted == [True] * 5 + [False] * 5
    assert w.dropped == 5
    assert w.q.qsize() == 5


def test_put_never_blocks():
    async def scenario():
        w = RecordingWriter(maxsize=10_000)
        start = time.perf_counter()
        for i in range(10_000):
            w.put(i)
        return time.perf_counter() - start

    assert run(scenario()) < 0.5


# ------------------------------------------------------------- failures


def test_transient_errors_retry_and_rows_are_written_exactly_once(no_backoff):
    failures = iter([OSError("db down"), OSError("db down")])

    async def scenario():
        w = RecordingWriter(fail=lambda batch: next(failures, None))
        w.start()
        for i in range(5):
            w.put(i)
        await _wait_until(lambda: w.written == 5)
        await w.stop(1)
        return w

    w = run(scenario())
    assert w.failed_batches == 2
    assert w.rows == [0, 1, 2, 3, 4]  # once each, no duplicates
    assert w.healthy is True and w.lost == 0


def test_in_flight_counts_the_batch_being_retried():
    """queue_depth alone reads 0 while a batch is stuck retrying; in_flight
    shows it, so "drained" means queue_depth == 0 and in_flight == 0."""
    down = True

    async def scenario():
        w = RecordingWriter(fail=lambda batch: OSError("db down") if down else None)
        w.start()
        for i in range(5):
            w.put(i)
        await _wait_until(lambda: w.failed_batches >= 1)
        during = w.stats()
        nonlocal down
        down = False
        await _wait_until(lambda: w.written == 5, timeout=5)
        await w.stop(1)
        return during, w.stats()

    during, after = run(scenario())
    assert during["queue_depth"] == 0 and during["in_flight"] == 5
    assert during["healthy"] is False
    assert after["in_flight"] == 0 and after["written"] == 5 and after["healthy"] is True


def test_bad_row_is_poisoned_and_good_rows_are_written(no_backoff):
    def fail(batch):
        return Exception("bad row") if "bad" in batch else None

    async def scenario():
        w = RecordingWriter(fail=fail)
        w.start()
        for item in ["a", "bad", "c", "d"]:
            w.put(item)
        await _wait_until(lambda: w.written + w.poisoned == 4)
        w.put("after")  # the worker is not stuck
        await _wait_until(lambda: w.written == 4)
        await w.stop(1)
        return w

    w = run(scenario())
    assert w.poisoned == 1
    assert sorted(w.rows) == ["a", "after", "c", "d"]


# ------------------------------------------------------------- shutdown


def test_stop_flushes_remaining_records():
    async def scenario():
        w = RecordingWriter(flush_interval_s=5)  # interval would never fire on its own
        w.start()
        for i in range(7):
            w.put(i)
        await w.stop(2)
        return w

    w = run(scenario())
    assert w.rows == list(range(7))
    assert w.lost == 0 and w.q.qsize() == 0


def test_stop_returns_within_timeout_and_counts_lost_when_db_keeps_failing(no_backoff):
    async def scenario():
        w = RecordingWriter(fail=lambda batch: OSError("db down"))
        w.start()
        for i in range(3):
            w.put(i)
        start = time.monotonic()
        await w.stop(0.3)
        return w, time.monotonic() - start

    w, elapsed = run(scenario())
    assert elapsed < 0.3 + 1  # stop(timeout) waits at most timeout + 1
    assert w.written == 0
    assert w.lost == 3
    assert w.healthy is False


def test_put_after_stop_is_counted_as_lost():
    async def scenario():
        w = RecordingWriter()
        w.start()
        await w.stop(1)
        return w, w.put("late")

    w, accepted = run(scenario())
    assert accepted is False and w.lost == 1


# ------------------------------------------------------------- UsageLogger


def _settings(**overrides):
    values = dict(usage_queue_max=100, usage_batch_size=10, usage_flush_interval_s=0.1)
    values.update(overrides)
    return SimpleNamespace(**values)


def _record(**overrides):
    values = {name: None for name in COLUMNS}
    values.update(
        ts=datetime.now(timezone.utc), request_id="req-1", team_id=1, status=200,
        prompt_tokens=3, completion_tokens=2, cost_usd=Decimal("0.000010"),
        saved_usd=Decimal("0"), latency_ms=12, attempts=1, pii_found=False,
        injection_flag=False, usage_estimated=False, stream=False,
    )
    values.update(overrides)
    return UsageRecord(**values)


def test_insert_sql_is_built_from_the_record_fields():
    assert INSERT_SQL.startswith("INSERT INTO usage_logs (ts, request_id, team_id,")
    assert INSERT_SQL.count("$") == len(COLUMNS) == 29
    assert f"${len(COLUMNS)})" in INSERT_SQL


def test_usage_logger_writes_a_batch_in_one_transaction():
    async def scenario():
        logger = UsageLogger(FakePool(), _settings())
        conn = FakeConn()
        await logger._write(conn, [_record(), _record(request_id="req-2")])
        return conn

    conn = run(scenario())
    assert conn.executed == [(INSERT_SQL, 15)]
    assert [row[COLUMNS.index("request_id")] for row in conn.rows] == ["req-1", "req-2"]
    assert all(len(row) == len(COLUMNS) for row in conn.rows)


def test_anonymous_records_are_capped_at_5_per_second(monkeypatch):
    clock = {"now": 1000.0}
    monkeypatch.setattr(usage_logger.time, "monotonic", lambda: clock["now"])

    async def scenario():
        logger = UsageLogger(FakePool(), _settings())
        first_second = [logger.log(_record(team_id=None)) for _ in range(8)]
        known = logger.log(_record(team_id=1))  # authenticated traffic is never capped
        clock["now"] = 1001.0
        next_second = logger.log(_record(team_id=None))
        return logger, first_second, known, next_second

    logger, first_second, known, next_second = run(scenario())
    assert first_second == [True] * 5 + [False] * 3
    assert known is True and next_second is True
    assert logger.stats()["suppressed_anonymous"] == 3


def run(coro):
    return asyncio.run(coro)
