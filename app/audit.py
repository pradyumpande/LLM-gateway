"""Tamper-evident audit log: every row stores the hash of the row before it.

    hash = sha256(prev_hash | canonical_json({ts, actor, event, details}))

Changing, inserting or removing a row in the middle breaks the chain, and
verify_chain() reports the first bad id. Truncating the *tail* is not
detectable by the chain alone: compare head_hash with an anchor saved
outside the database.

Two write paths:
  * audit(...)      queued via AuditWriter: for events on the request path.
  * audit_now(...)  synchronous: for admin actions that must be durable. If it
                    fails after the action succeeded, an ERROR is logged and the
                    action is NOT undone.

Rows hold types, names and counts only, never matched PII values or keys.
"""

import hashlib
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from app.usage.writer import BatchWriter

log = logging.getLogger("gateway.audit")

GENESIS = "0" * 64
LOCK_ID = 727001  # arbitrary constant: one chain, so one lock across all gateway instances


def _sanitize(o: Any) -> Any:
    """Make `details` round-trip exactly through Postgres jsonb.

    No floats: jsonb may re-format numbers and the verifier would then compute
    a different hash. Money and other non-JSON types become strings.
    """
    if isinstance(o, dict):
        return {str(k): _sanitize(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_sanitize(v) for v in o]
    if o is None or isinstance(o, (bool, int)):
        return o
    if isinstance(o, str):
        return o.replace("\x00", "")  # jsonb cannot store NUL
    if isinstance(o, float):
        return f"{o:.6f}"
    return str(o)


def canonical(o: Any) -> str:
    return json.dumps(o, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def row_hash(prev_hash: str, ts: datetime, actor: str, event: str, details: Any) -> str:
    body = canonical(
        {
            "ts": ts.astimezone(timezone.utc).isoformat(),
            "actor": actor,
            "event": event,
            "details": details,
        }
    )
    return hashlib.sha256(f"{prev_hash}|{body}".encode("utf-8")).hexdigest()


@dataclass
class AuditEvent:
    ts: datetime
    actor: str
    event: str
    details: dict


class AuditWriter(BatchWriter):
    name = "audit"

    def __init__(self, pool, settings):
        super().__init__(
            pool,
            maxsize=settings.audit_queue_max,
            batch_size=50,
            flush_interval_s=0.5,
        )

    @staticmethod
    def _event(actor: Any, event: Any, details: dict | None) -> AuditEvent:
        return AuditEvent(
            datetime.now(timezone.utc),
            str(actor)[:100],
            str(event)[:100],
            _sanitize(details or {}),
        )

    def log(self, actor, event, details=None) -> bool:
        """Request path: non-blocking, never raises."""
        return self.put(self._event(actor, event, details))

    async def write_now(self, actor, event, details=None) -> None:
        """Admin actions: durable before returning. May raise."""
        async with self.pool.acquire(timeout=5) as conn:
            await self._write(conn, [self._event(actor, event, details)])
        self.written += 1

    async def _write(self, conn, batch: list[AuditEvent]) -> None:
        async with conn.transaction():
            # Serialise writers: two instances must not both extend the same head
            # and fork the chain. Released automatically at commit/rollback.
            await conn.execute("SELECT pg_advisory_xact_lock($1)", LOCK_ID)
            prev = (
                await conn.fetchval("SELECT hash FROM audit_log ORDER BY id DESC LIMIT 1")
                or GENESIS
            )
            for ev in batch:
                h = row_hash(prev, ev.ts, ev.actor, ev.event, ev.details)
                await conn.execute(
                    "INSERT INTO audit_log (ts, actor, event, details, prev_hash, hash) "
                    "VALUES ($1, $2, $3, $4::jsonb, $5, $6)",
                    ev.ts, ev.actor, ev.event, json.dumps(ev.details), prev, h,
                )
                prev = h


# ---- module-level entry points (the call sites don't need the app object) ----
_writer: AuditWriter | None = None


def set_writer(writer: AuditWriter | None) -> None:
    global _writer
    _writer = writer


async def audit(_db: Any, actor: str, event: str, details: dict | None = None) -> None:
    """Queued audit event. `_db` is unused; kept so older call sites still work."""
    if _writer is None:
        log.warning("audit writer not running; event %s not recorded", event)
        return
    _writer.log(actor, event, details)


async def audit_now(actor: str, event: str, details: dict | None = None) -> None:
    """Durable audit event for admin actions. Never raises into the caller."""
    if _writer is None:
        log.error("AUDIT WRITER NOT RUNNING: %s not recorded", event)
        return
    try:
        await _writer.write_now(actor, event, details)
    except Exception:
        log.exception("AUDIT WRITE FAILED for %s (the action itself already happened)", event)


async def verify_chain(pool, batch: int = 1000) -> dict:
    """Walk the whole chain from GENESIS and report the first broken row."""
    prev, last_id, checked = GENESIS, 0, 0
    async with pool.acquire() as conn:
        while True:
            rows = await conn.fetch(
                "SELECT id, ts, actor, event, details, prev_hash, hash FROM audit_log "
                "WHERE id > $1 ORDER BY id LIMIT $2",
                last_id, batch,
            )
            if not rows:
                return {
                    "ok": True,
                    "checked": checked,
                    "head_id": last_id or None,
                    "head_hash": prev if checked else None,
                }
            for r in rows:
                details = json.loads(r["details"]) if r["details"] is not None else {}
                if r["prev_hash"] != prev:
                    return {"ok": False, "checked": checked, "first_bad_id": r["id"],
                            "reason": "prev_hash mismatch"}
                if row_hash(prev, r["ts"], r["actor"], r["event"], details) != r["hash"]:
                    return {"ok": False, "checked": checked, "first_bad_id": r["id"],
                            "reason": "row hash mismatch"}
                prev, last_id, checked = r["hash"], r["id"], checked + 1
