from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Optional

from app.audit import audit
from app.auth import AuthContext
from app.telemetry import stage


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
    with stage("budget"):
        month = month or current_month()
        key = spend_key(ctx.team_id, month)
        spent = float(await redis.get(key) or 0)
        available = spent < float(ctx.budget_usd)
        if not available:
            # At most one audit row per team per hour, not one per rejected request.
            if await redis.set(
                f"alert:budget_exceeded:{ctx.team_id}:{month}", 1, nx=True, ex=3600
            ):
                await audit(
                    None,
                    f"team:{ctx.team_id}",
                    "budget_exceeded",
                    {"budget_usd": str(ctx.budget_usd), "spent_usd": f"{spent:.6f}"},
                )
        return available, key, spent


async def record_spend(
    redis: Any,
    db: Any,
    ctx: AuthContext,
    month: str,
    cost: Decimal,
) -> float:
    with stage("spend"):
        key = spend_key(ctx.team_id, month)
        new_spend = float(
            await redis.incrbyfloat(key, format(cost, "f"))
        )
        await redis.expire(key, _SPEND_TTL_SECONDS)

        if new_spend >= float(ctx.budget_usd) * 0.8:
            alert_created = await redis.set(
                alert_key(ctx.team_id, month),
                "1",
                nx=True,
                ex=_SPEND_TTL_SECONDS,
            )
            if alert_created:
                await audit(
                    db,
                    f"team:{ctx.team_id}",
                    "budget_80_percent",
                    {
                        "team_id": ctx.team_id,
                        "month": month,
                        "spend_usd": f"{new_spend:.6f}",
                        "budget_usd": str(ctx.budget_usd),
                    },
                )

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
