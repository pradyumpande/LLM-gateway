import asyncio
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


def test_record_spend_increments_expires_and_audits_at_threshold(monkeypatch):
    audit = AsyncMock()
    monkeypatch.setattr("app.budget.audit", audit)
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
    database.execute.assert_not_awaited()  # queued via audit(), never inserted directly
    audit.assert_awaited_once_with(
        database,
        "team:5",
        "budget_80_percent",
        {
            "team_id": 5,
            "month": "2026-11",
            "spend_usd": "8.000000",
            "budget_usd": "10",
        },
    )


def test_record_spend_only_audits_once_when_warning_guard_exists(monkeypatch):
    audit = AsyncMock()
    monkeypatch.setattr("app.budget.audit", audit)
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

    audit.assert_not_awaited()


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


def test_budget_exceeded_is_audited_once_per_hour(monkeypatch):
    audit = AsyncMock()
    monkeypatch.setattr("app.budget.audit", audit)
    redis = SimpleNamespace(
        get=AsyncMock(return_value="12.5"),
        set=AsyncMock(side_effect=[True, None]),  # second call: guard already set
    )

    first = asyncio.run(check_budget(redis, _context(), "2026-11"))
    second = asyncio.run(check_budget(redis, _context(), "2026-11"))

    assert first[0] is False and second[0] is False
    redis.set.assert_awaited_with(
        "alert:budget_exceeded:5:2026-11", 1, nx=True, ex=3600
    )
    audit.assert_awaited_once_with(
        None,
        "team:5",
        "budget_exceeded",
        {"budget_usd": "10", "spent_usd": "12.500000"},
    )


def test_check_budget_under_limit_does_not_audit(monkeypatch):
    audit = AsyncMock()
    monkeypatch.setattr("app.budget.audit", audit)
    redis = SimpleNamespace(get=AsyncMock(return_value="1"), set=AsyncMock())

    assert asyncio.run(check_budget(redis, _context(), "2026-11"))[0] is True
    redis.set.assert_not_awaited()
    audit.assert_not_awaited()

