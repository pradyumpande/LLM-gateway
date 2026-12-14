import json
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Optional

from app.auth import AuthContext


_SPEND_TTL_SECONDS = 40 * 24 * 60 * 60


def current_month(now: Optional[datetime] = None) -> str:
    return (now or datetime.now(timezone.utc)).strftime("%Y-%m")


def spend_key(team_id: int, month: Optional[str] = None) -> str:
    return f"spend:{team_id}:{month or current_month()}"


def alert_key(team_id: int, month: Optional[str] = None) -> str:
    return f"alert80:{team_id}:{month or current_month()}"


async def check_budget(
    redis: Any,
    ctx: AuthContext,
    month: Optional[str] = None,
) -> tuple[bool, str, float]:
    key = spend_key(ctx.team_id, month)
    spent = float(await redis.get(key) or 0)
    return spent < float(ctx.budget_usd), key, spent


async def record_spend(
    redis: Any,
    db: Any,
    ctx: AuthContext,
    month: str,
    cost: Decimal,
) -> float:
    key = spend_key(ctx.team_id, month)
    new_spend = float(
        await redis.incrbyfloat(key, format(cost, "f"))
    )
    await redis.expire(key, _SPEND_TTL_SECONDS)

    if new_spend >= float(ctx.budget_usd) * 0.8:
        warning_key = alert_key(ctx.team_id, month)
        alert_created = await redis.set(
            warning_key,
            "1",
            nx=True,
            ex=_SPEND_TTL_SECONDS,
        )
        if alert_created:
            details = json.dumps(
                {
                    "team_id": ctx.team_id,
                    "month": month,
                    "spend_usd": new_spend,
                    "budget_usd": str(ctx.budget_usd),
                }
            )
            try:
                await db.execute(
                    """
                    INSERT INTO audit_log (actor, event, details)
                    VALUES ($1, $2, $3::jsonb)
                    """,
                    f"team:{ctx.team_id}",
                    "budget_80_percent",
                    details,
                )
            except Exception:
                await redis.delete(warning_key)
                raise

    return new_spend


async def reseed_spend(db: Any, redis: Any) -> int:
    """Rebuild this month's Redis spend counters from usage_logs.

    Redis can restart and forget the counters; usage_logs is the source of
    truth. NX means a live counter is never overwritten. Returns how many
    counters were (re)created.

    Limit: rows still queued in the usage writer (or dropped) are not in the
    table yet, so a reseeded counter can be slightly low. Budgets are soft limits.
    """
    now = datetime.now(timezone.utc)
    month = current_month(now)
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    rows = await db.fetch(
        """
        SELECT team_id, COALESCE(SUM(cost_usd), 0) AS spent
        FROM usage_logs
        WHERE team_id IS NOT NULL AND ts >= $1
        GROUP BY team_id
        """,
        month_start,
    )
    seeded = 0
    for row in rows:
        created = await redis.set(
            spend_key(row["team_id"], month),
            format(row["spent"], "f"),
            nx=True,
            ex=_SPEND_TTL_SECONDS,
        )
        seeded += bool(created)
    return seeded
