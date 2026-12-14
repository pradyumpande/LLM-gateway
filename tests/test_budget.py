import asyncio
import json
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

from app.auth import AuthContext
from app.budget import check_budget, current_month, record_spend, reseed_spend, spend_key


def _context(budget=Decimal("10")):
    return AuthContext(
        team_id=5,
        key_id=7,
        team_name="test-team",
        rpm=60,
        burst=10,
        budget_usd=budget,
        pii_action="mask",
    )


def test_check_budget_reads_monthly_team_spend():
    redis = SimpleNamespace(get=AsyncMock(return_value="3.25"))

    result = asyncio.run(check_budget(redis, _context(), "2026-11"))

    assert result == (True, "spend:5:2026-11", 3.25)
    redis.get.assert_awaited_once_with("spend:5:2026-11")
    assert spend_key(5, "2026-11") == "spend:5:2026-11"


def test_record_spend_increments_expires_and_audits_at_threshold():
    redis = SimpleNamespace(
        incrbyfloat=AsyncMock(return_value=8.0),
        expire=AsyncMock(return_value=True),
        set=AsyncMock(return_value=True),
        delete=AsyncMock(),
    )
    database = SimpleNamespace(execute=AsyncMock())

    spent = asyncio.run(
        record_spend(
            redis,
            database,
            _context(),
            "2026-11",
            Decimal("8"),
        )
    )

    assert spent == 8.0
    redis.incrbyfloat.assert_awaited_once_with("spend:5:2026-11", "8")
    redis.expire.assert_awaited_once_with("spend:5:2026-11", 40 * 24 * 60 * 60)
    redis.set.assert_awaited_once_with(
        "alert80:5:2026-11",
        "1",
        nx=True,
        ex=40 * 24 * 60 * 60,
    )
    query, actor, event, details = database.execute.await_args.args
    assert "INSERT INTO audit_log" in query
    assert actor == "team:5"
    assert event == "budget_80_percent"
    assert json.loads(details) == {
        "team_id": 5,
        "month": "2026-11",
        "spend_usd": 8.0,
        "budget_usd": "10",
    }


def test_record_spend_only_audits_once_when_warning_guard_exists():
    redis = SimpleNamespace(
        incrbyfloat=AsyncMock(return_value=9.0),
        expire=AsyncMock(return_value=True),
        set=AsyncMock(return_value=None),
        delete=AsyncMock(),
    )
    database = SimpleNamespace(execute=AsyncMock())

    asyncio.run(
        record_spend(
            redis,
            database,
            _context(),
            "2026-11",
            Decimal("1"),
        )
    )

    database.execute.assert_not_awaited()


def test_reseed_spend_rebuilds_missing_counters_without_overwriting_live_ones():
    db = SimpleNamespace(
        fetch=AsyncMock(
            return_value=[
                {"team_id": 5, "spent": Decimal("1.250000")},
                {"team_id": 6, "spent": Decimal("0.500000")},
            ]
        )
    )
    # team 5's key is missing (created), team 6 already has a live counter (NX refuses)
    redis = SimpleNamespace(set=AsyncMock(side_effect=[True, None]))

    seeded = asyncio.run(reseed_spend(db, redis))

    assert seeded == 1
    query, month_start = db.fetch.await_args.args
    assert "FROM usage_logs" in query and "team_id IS NOT NULL" in query
    assert month_start.day == 1 and month_start.hour == 0
    assert current_month(month_start) == current_month()
    month = current_month()
    redis.set.assert_any_await(
        f"spend:5:{month}", "1.250000", nx=True, ex=40 * 24 * 60 * 60
    )
    redis.set.assert_any_await(
        f"spend:6:{month}", "0.500000", nx=True, ex=40 * 24 * 60 * 60
    )

