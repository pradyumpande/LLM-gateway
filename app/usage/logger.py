"""Usage log: one row per /v1 request, written in the background."""

import time
from dataclasses import astuple, dataclass, fields
from datetime import datetime
from decimal import Decimal

from app.usage.writer import BatchWriter

_ANON_ROWS_PER_SECOND = 5


@dataclass
class UsageRecord:
    ts: datetime
    request_id: str
    team_id: int | None
    key_id: int | None
    model_requested: str | None
    model_used: str | None
    provider: str | None
    cache_status: str | None
    status: int
    prompt_tokens: int
    completion_tokens: int
    cost_usd: Decimal
    saved_usd: Decimal
    latency_ms: int
    overhead_ms: int | None
    provider_ms: int | None
    attempts: int
    fallback_chain: str | None
    pii_found: bool
    injection_flag: bool
    route_tier: str | None
    route_score: int | None
    usage_estimated: bool
    stream: bool
    error_code: str | None
    output_action: str | None
    variant: str | None
    prompt_ref: str | None
    trace_id: str | None


# Built from the dataclass, so the INSERT can never drift out of sync with the record.
COLUMNS = [f.name for f in fields(UsageRecord)]
INSERT_SQL = (
    f"INSERT INTO usage_logs ({', '.join(COLUMNS)}) "
    f"VALUES ({', '.join(f'${i + 1}' for i in range(len(COLUMNS)))})"
)


class UsageLogger(BatchWriter):
    name = "usage"

    def __init__(self, pool, settings):
        super().__init__(
            pool,
            maxsize=settings.usage_queue_max,
            batch_size=settings.usage_batch_size,
            flush_interval_s=settings.usage_flush_interval_s,
        )
        self._anon_sec = 0
        self._anon_n = 0
        self.suppressed = 0

    def log(self, rec: UsageRecord) -> bool:
        if rec.team_id is None:
            # Unauthenticated: cap rows per second so a flood of bad keys
            # can't fill the table.
            sec = int(time.monotonic())
            if sec != self._anon_sec:
                self._anon_sec, self._anon_n = sec, 0
            if self._anon_n >= _ANON_ROWS_PER_SECOND:
                self.suppressed += 1
                return False
            self._anon_n += 1
        return self.put(rec)

    async def _write(self, conn, batch: list) -> None:
        rows = [astuple(r) for r in batch]
        async with conn.transaction():  # all-or-nothing, so a retry can't duplicate rows
            await conn.executemany(INSERT_SQL, rows, timeout=15)

    def stats(self) -> dict:
        return {**super().stats(), "suppressed_anonymous": self.suppressed}
