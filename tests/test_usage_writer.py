import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

import asyncpg

from app.usage import logger as usage_logger
from app.usage.logger import COLUMNS, INSERT_SQL, UsageLogger, UsageRecord
from app.usage.writer import BatchWriter


class FakePool:
    def __init__(self):
        self.conn = SimpleNamespace()

    @asynccontextmanager
    async def acquire(self, timeout=None):
        yield self.conn


class RecordingWriter(BatchWriter):
    """Records each batch; `fail` decides per batch what (if anything) to raise."""

    name = "test"

    def __init__(self, fail=None, **kwargs):
        kwargs.setdefault("maxsize", 100)
        kwargs.setdefault("batch_size", 10)
        kwargs.setdefault("flush_interval_s", 0.05)
        super().__init__(FakePool(), **kwargs)
        self.batches: list[list] = []
        self.fail = fail or (lambda batch: None)

    async def _write(self, conn, batch):
        exc = self.fail(batch)
        if exc is not None:
            raise exc
        self.batches.append(list(batch))


def run(coro):
    return asyncio.run(coro)


def test_put_never_raises_and_counts_drops_when_full():
    async def scenario():
        writer = RecordingWriter(maxsize=2)  # not started: nothing drains
        results = [writer.put(i) for i in range(5)]
        return writer, results

    writer, results = run(scenario())
    assert results == [True, True, False, False, False]
    assert writer.dropped == 3
    assert writer.stats()["queue_depth"] == 2


def test_items_are_written_in_bounded_batches():
    async def scenario():
        writer = RecordingWriter(batch_size=10)
        writer.start()
        for i in range(25):
            writer.put(i)
        await writer.stop(5)
        return writer

    writer = run(scenario())
    assert sorted(x for b in writer.batches for x in b) == list(range(25))
    assert all(len(b) <= 10 for b in writer.batches)
    assert writer.written == 25
    assert writer.lost == writer.dropped == 0


def test_transient_failure_is_retried_until_it_succeeds(monkeypatch):
    monkeypatch.setattr("app.usage.writer.random.uniform", lambda a, b: 0)
    failures = iter([ConnectionRefusedError("db down")])

    async def scenario():
        writer = RecordingWriter(fail=lambda batch: next(failures, None))
        writer.start()
        writer.put("a")
        writer.put("b")
        await writer.stop(5)
        return writer

    writer = run(scenario())
    assert writer.failed_batches == 1
    assert writer.written == 2
    assert writer.healthy is True
    assert writer.lost == 0


def test_bad_record_is_isolated_and_counted_as_poisoned():
    def fail(batch):
        if "bad" in batch:
            return asyncpg.exceptions.DataError("bad value")
        return None

    async def scenario():
        writer = RecordingWriter(fail=fail)
        writer.start()
        for item in ["a", "bad", "c"]:
            writer.put(item)
        await writer.stop(5)
        return writer

    writer = run(scenario())
    assert writer.poisoned == 1
    assert writer.written == 2
    assert sorted(x for b in writer.batches for x in b) == ["a", "c"]


def test_stop_counts_unwritten_records_as_lost_when_database_stays_down():
    async def scenario():
        writer = RecordingWriter(fail=lambda batch: OSError("db down"))
        writer.start()
        for i in range(3):
            writer.put(i)
        await writer.stop(0.2)
        return writer

    writer = run(scenario())
    assert writer.written == 0
    assert writer.lost == 3
    assert writer.healthy is False


def test_put_after_stop_is_counted_not_silently_queued():
    async def scenario():
        writer = RecordingWriter()
        writer.start()
        await writer.stop(1)
        return writer, writer.put("late")

    writer, accepted = run(scenario())
    assert accepted is False
    assert writer.lost == 1


# ---------------------------------------------------------------- UsageLogger


def _settings(**overrides):
    values = dict(usage_queue_max=100, usage_batch_size=10, usage_flush_interval_s=0.05)
    values.update(overrides)
    return SimpleNamespace(**values)


def _record(**overrides):
    values = {name: None for name in COLUMNS}
    values.update(
        ts=datetime.now(timezone.utc),
        request_id="req-1",
        team_id=1,
        status=200,
        prompt_tokens=3,
        completion_tokens=2,
        cost_usd=Decimal("0.000010"),
        saved_usd=Decimal("0"),
        latency_ms=12,
        attempts=1,
        pii_found=False,
        injection_flag=False,
        usage_estimated=False,
        stream=False,
    )
    values.update(overrides)
    return UsageRecord(**values)


def test_insert_sql_matches_record_fields():
    assert INSERT_SQL.startswith("INSERT INTO usage_logs (ts, request_id, team_id,")
    assert INSERT_SQL.count("$") == len(COLUMNS) == 29
    assert f"${len(COLUMNS)})" in INSERT_SQL


def test_anonymous_records_are_capped_per_second(monkeypatch):
    monkeypatch.setattr(usage_logger.time, "monotonic", lambda: 1000.0)

    async def scenario():
        writer = UsageLogger(FakePool(), _settings())
        anon = [writer.log(_record(team_id=None)) for _ in range(7)]
        known = writer.log(_record(team_id=1))
        return writer, anon, known

    writer, anon, known = run(scenario())
    assert anon == [True] * 5 + [False] * 2
    assert known is True
    assert writer.stats()["suppressed_anonymous"] == 2
    assert writer.stats()["queue_depth"] == 6


def test_usage_logger_writes_batch_in_one_transaction():
    calls = []

    class Conn:
        @asynccontextmanager
        async def transaction(self):
            calls.append("begin")
            yield
            calls.append("commit")

        async def executemany(self, sql, rows, timeout=None):
            calls.append((sql, rows, timeout))

    record = _record()

    async def scenario():
        writer = UsageLogger(FakePool(), _settings())
        await writer._write(Conn(), [record])

    run(scenario())
    assert calls[0] == "begin" and calls[-1] == "commit"
    sql, rows, timeout = calls[1]
    assert sql == INSERT_SQL
    assert rows[0][COLUMNS.index("request_id")] == "req-1"
    assert len(rows[0]) == len(COLUMNS)
    assert timeout == 15
