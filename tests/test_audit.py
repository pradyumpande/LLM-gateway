import asyncio
import json
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

from app.audit import GENESIS, LOCK_ID, AuditWriter, _sanitize, row_hash, verify_chain


def test_sanitize_makes_details_jsonb_stable():
    assert _sanitize(
        {"cost": Decimal("0.10"), "ratio": 0.5, "rules": ("a", "b"), 1: "x\x00y", "ok": True}
    ) == {"cost": "0.10", "ratio": "0.500000", "rules": ["a", "b"], "1": "xy", "ok": True}


def test_row_hash_is_deterministic_and_order_independent():
    ts = datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc)
    a = row_hash(GENESIS, ts, "admin", "team_created", {"a": "1", "b": "2"})
    b = row_hash(GENESIS, ts, "admin", "team_created", {"b": "2", "a": "1"})
    # same instant in another timezone hashes the same
    c = row_hash(GENESIS, ts.astimezone(timezone(timedelta(hours=5, minutes=30))),
                 "admin", "team_created", {"a": "1", "b": "2"})
    assert a == b == c and len(a) == 64
    assert a != row_hash(GENESIS, ts, "mallory", "team_created", {"a": "1", "b": "2"})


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
