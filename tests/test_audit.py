import asyncio
import json
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import asyncpg
import pytest

from app.audit import GENESIS, LOCK_ID, AuditWriter, _sanitize, row_hash, verify_chain
from app.config import Settings


def test_sanitize_makes_details_jsonb_stable():
    assert _sanitize(
        {"cost": Decimal("0.10"), "ratio": 0.5, "rules": ("a", "b"), 1: "x\x00y", "ok": True,
         "n": 3, "none": None, "nested": {"f": 1.25, "l": [2.0]}}
    ) == {"cost": "0.10", "ratio": "0.500000", "rules": ["a", "b"], "1": "xy", "ok": True,
          "n": 3, "none": None, "nested": {"f": "1.250000", "l": ["2.000000"]}}


TS = datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc)
BASE = (GENESIS, TS, "admin", "team_created", {"a": "1", "b": "2"})


def test_row_hash_is_deterministic():
    assert row_hash(*BASE) == row_hash(*BASE)
    assert len(row_hash(*BASE)) == 64
    # key order and the timezone the instant is expressed in do not matter
    assert row_hash(GENESIS, TS.astimezone(timezone(timedelta(hours=5, minutes=30))),
                    "admin", "team_created", {"b": "2", "a": "1"}) == row_hash(*BASE)


@pytest.mark.parametrize(
    "index, changed",
    [
        (0, "f" * 64),
        (1, TS + timedelta(microseconds=1)),
        (2, "mallory"),
        (3, "team_updated"),
        (4, {"a": "1", "b": "3"}),
    ],
)
def test_row_hash_changes_if_any_field_changes(index, changed):
    fields = list(BASE)
    fields[index] = changed
    assert row_hash(*fields) != row_hash(*BASE)


class FakeTable:
    """In-memory audit_log good enough for the writer and the verifier."""

    def __init__(self):
        self.rows: list[dict] = []
        self.locked_with = []

    @asynccontextmanager
    async def transaction(self):
        yield

    async def execute(self, sql, *args):
        if "pg_advisory_xact_lock" in sql:
            self.locked_with.append(args[0])
            return
        ts, actor, event, details, prev_hash, h = args
        self.rows.append({"id": len(self.rows) + 1, "ts": ts, "actor": actor, "event": event,
                          "details": details, "prev_hash": prev_hash, "hash": h})

    async def fetchval(self, sql):
        return self.rows[-1]["hash"] if self.rows else None

    async def fetch(self, sql, last_id, limit):
        return [r for r in self.rows if r["id"] > last_id][:limit]

    @asynccontextmanager
    async def acquire(self, timeout=None):
        yield self


def _write(table, events):
    writer = AuditWriter(table, SimpleNamespace(audit_queue_max=10))
    batch = [writer._event(*e) for e in events]
    asyncio.run(writer._write(table, batch))


def test_writer_chains_rows_and_verifier_accepts_them():
    table = FakeTable()
    _write(table, [("admin", "team_created", {"team_id": 1}), ("admin", "key_created", {"key_id": 2})])
    _write(table, [("team:1", "guardrail_block", {"code": "pii_detected", "pii": {"EMAIL": 1}})])

    assert table.locked_with == [LOCK_ID, LOCK_ID]
    assert table.rows[0]["prev_hash"] == GENESIS
    assert table.rows[1]["prev_hash"] == table.rows[0]["hash"]
    assert table.rows[2]["prev_hash"] == table.rows[1]["hash"]
    result = asyncio.run(verify_chain(table, batch=2))  # small pages: exercises paging
    assert result == {"ok": True, "checked": 3, "head_id": 3, "head_hash": table.rows[2]["hash"]}


def test_verifier_reports_first_tampered_row():
    table = FakeTable()
    _write(table, [("admin", "a", {}), ("admin", "b", {}), ("admin", "c", {})])

    table.rows[1]["actor"] = "mallory"
    assert asyncio.run(verify_chain(table)) == {
        "ok": False, "checked": 1, "first_bad_id": 2, "reason": "row hash mismatch",
    }

    table.rows[1]["actor"] = "admin"
    table.rows[1]["details"] = json.dumps({"x": "1"})
    assert asyncio.run(verify_chain(table))["first_bad_id"] == 2

    table.rows[1]["details"] = "{}"
    del table.rows[1]  # removing a middle row breaks the next link
    assert asyncio.run(verify_chain(table)) == {
        "ok": False, "checked": 1, "first_bad_id": 3, "reason": "prev_hash mismatch",
    }


def test_empty_chain_is_ok():
    assert asyncio.run(verify_chain(FakeTable())) == {
        "ok": True, "checked": 0, "head_id": None, "head_hash": None,
    }


# ---------------------------------------------------------------- real database
# These write real, permanent rows to audit_log (it is append-only by design),
# tagged with a unique actor per run. The tamper test restores the row and
# re-enables the trigger in `finally`.


@pytest.fixture
def db_pool():
    dsn = Settings().database_url or "postgresql://gateway:gateway@localhost:5432/gateway"

    async def probe():
        conn = await asyncpg.connect(dsn, timeout=5)
        await conn.close()

    try:
        asyncio.run(probe())
    except Exception:
        pytest.skip("audit integration tests need the docker-compose Postgres")
    return dsn  # pools are loop-bound, so each test opens its own


def _run_with_pool(dsn, fn):
    async def runner():
        pool = await asyncpg.create_pool(dsn, min_size=1, max_size=10)
        try:
            return await fn(pool)
        finally:
            await pool.close()

    return asyncio.run(runner())


EVENTS = [
    {"text": "héllo wörld ✓ 日本語", "emoji": "🔐"},
    {"nested": {"deep": {"list": [1, 2, {"x": "y"}]}}},
    {"count": 42, "negative": -7, "big": 2**53 + 1},
    {"flag": True, "other": False, "nothing": None},
    {"money": Decimal("12.345000"), "ratio": 0.333333333},
    {"quote": 'he said "hi" \\ back', "nul": "a\x00b"},
    {},
]


def test_real_chain_round_trips_jsonb_and_detects_tampering(db_pool):
    actor = f"test:{uuid.uuid4().hex[:12]}"
    settings = SimpleNamespace(audit_queue_max=100)

    async def scenario(pool):
        writer = AuditWriter(pool, settings)
        for i in range(20):
            await writer.write_now(actor, f"evt_{i}", EVENTS[i % len(EVENTS)])
        intact = await verify_chain(pool)

        async with pool.acquire() as conn:
            target_id, original = await conn.fetchrow(
                "SELECT id, event FROM audit_log WHERE actor = $1 ORDER BY id OFFSET 7 LIMIT 1",
                actor,
            )
            await conn.execute("ALTER TABLE audit_log DISABLE TRIGGER audit_no_update_delete")
            try:
                await conn.execute("UPDATE audit_log SET event = 'tampered' WHERE id = $1", target_id)
                tampered = await verify_chain(pool)
                await conn.execute("UPDATE audit_log SET event = $2 WHERE id = $1", target_id, original)
            finally:
                await conn.execute("ALTER TABLE audit_log ENABLE TRIGGER audit_no_update_delete")
        repaired = await verify_chain(pool)
        return intact, target_id, tampered, repaired

    intact, target_id, tampered, repaired = _run_with_pool(db_pool, scenario)
    assert intact["ok"] is True and intact["checked"] >= 20
    assert tampered == {"ok": False, "checked": tampered["checked"],
                        "first_bad_id": target_id, "reason": "row hash mismatch"}
    assert repaired["ok"] is True and repaired["head_hash"] == intact["head_hash"]


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE audit_log SET actor = 'mallory' WHERE id = (SELECT max(id) FROM audit_log)",
        "DELETE FROM audit_log WHERE id = (SELECT max(id) FROM audit_log)",
        "TRUNCATE audit_log",
    ],
)
def test_triggers_block_update_delete_truncate(db_pool, statement):
    async def scenario(pool):
        writer = AuditWriter(pool, SimpleNamespace(audit_queue_max=10))
        await writer.write_now("test:trigger", "trigger_probe", {})  # make sure a row exists
        async with pool.acquire() as conn:
            tx = conn.transaction()
            await tx.start()
            try:
                with pytest.raises(asyncpg.PostgresError, match="append-only"):
                    await conn.execute(statement)
            finally:
                await tx.rollback()  # even if the trigger were missing, nothing is lost

    _run_with_pool(db_pool, scenario)


def test_concurrent_write_now_keeps_one_valid_chain(db_pool):
    actor = f"test:{uuid.uuid4().hex[:12]}"

    async def scenario(pool):
        writer = AuditWriter(pool, SimpleNamespace(audit_queue_max=10))
        await asyncio.gather(*(writer.write_now(actor, "concurrent", {"i": i}) for i in range(50)))
        count = await pool.fetchval("SELECT count(*) FROM audit_log WHERE actor = $1", actor)
        return count, await verify_chain(pool), writer.written

    count, result, written = _run_with_pool(db_pool, scenario)
    assert count == 50 and written == 50
    assert result["ok"] is True

