"""Web console: the static UI under /ui and the JSON it reads.

These endpoints live outside /v1 on purpose: the observability middleware logs
every /v1 request as usage, and looking at your usage must not count as usage.
They return metadata only (counts, costs, statuses), never prompt or reply text,
which the gateway does not store.
"""

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse

from app.admin.routes import require_admin_token
from app.auth import AuthContext, authenticate
from app.budget import current_month, spend_key

STATIC_DIR = Path(__file__).parent / "static"
MAX_ROWS = 200

router = APIRouter(include_in_schema=False)
admin_router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(require_admin_token)])

_SUMMARY_SQL = """
SELECT count(*)                                                        AS requests,
       count(*) FILTER (WHERE status < 400)                            AS ok,
       count(*) FILTER (WHERE status >= 400)                           AS errors,
       count(*) FILTER (WHERE status = 429)                            AS rate_limited,
       count(*) FILTER (WHERE cache_status IN ('exact_hit', 'semantic_hit')) AS cache_hits,
       count(*) FILTER (WHERE cache_status = 'semantic_hit')           AS semantic_hits,
       coalesce(sum(prompt_tokens), 0)                                 AS prompt_tokens,
       coalesce(sum(completion_tokens), 0)                             AS completion_tokens,
       coalesce(sum(cost_usd), 0)                                      AS cost_usd,
       coalesce(sum(saved_usd), 0)                                     AS saved_usd,
       coalesce(round(avg(latency_ms)), 0)                             AS avg_latency_ms,
       coalesce(percentile_disc(0.95) WITHIN GROUP (ORDER BY latency_ms), 0) AS p95_latency_ms,
       count(*) FILTER (WHERE pii_found)                               AS pii_requests,
       count(*) FILTER (WHERE injection_flag)                          AS injection_flags,
       count(*) FILTER (WHERE attempts > 1)                            AS fallbacks
FROM usage_logs
WHERE ($1::int IS NULL OR team_id = $1) AND ts >= $2
"""

_RECENT_SQL = """
SELECT u.ts, u.request_id, u.team_id, t.name AS team_name, u.model_requested, u.model_used,
       u.provider, u.cache_status, u.status, u.prompt_tokens, u.completion_tokens,
       u.cost_usd, u.saved_usd, u.latency_ms, u.overhead_ms, u.route_tier, u.route_score,
       u.fallback_chain, u.attempts, u.pii_found, u.injection_flag, u.error_code,
       u.output_action, u.stream, u.variant, u.prompt_ref, u.trace_id
FROM usage_logs u LEFT JOIN teams t ON t.id = u.team_id
WHERE ($1::int IS NULL OR u.team_id = $1)
  AND ($3::text IS NULL OR u.request_id = $3)
ORDER BY u.ts DESC
LIMIT $2
"""

_BY_MODEL_SQL = """
SELECT coalesce(model_used, '(none)') AS model, coalesce(provider, '-') AS provider,
       count(*) AS requests, coalesce(sum(cost_usd), 0) AS cost_usd,
       coalesce(round(avg(latency_ms)), 0) AS avg_latency_ms
FROM usage_logs
WHERE ($1::int IS NULL OR team_id = $1) AND ts >= $2
GROUP BY 1, 2 ORDER BY requests DESC LIMIT 20
"""

_DAILY_SQL = """
SELECT to_char(date_trunc('day', ts), 'YYYY-MM-DD') AS day, count(*) AS requests,
       coalesce(sum(cost_usd), 0) AS cost_usd,
       count(*) FILTER (WHERE status >= 400) AS errors
FROM usage_logs
WHERE ($1::int IS NULL OR team_id = $1) AND ts >= now() - interval '14 days'
GROUP BY 1 ORDER BY 1
"""

_BY_TEAM_SQL = """
SELECT t.id, t.name, t.monthly_budget_usd, t.rate_limit_rpm, t.burst, t.pii_action,
       t.output_action, count(u.id) AS requests, coalesce(sum(u.cost_usd), 0) AS cost_usd,
       count(u.id) FILTER (WHERE u.status >= 400) AS errors,
       (SELECT count(*) FROM api_keys k WHERE k.team_id = t.id AND k.active) AS active_keys
FROM teams t LEFT JOIN usage_logs u ON u.team_id = t.id AND u.ts >= $1
GROUP BY t.id ORDER BY requests DESC, t.id
"""


def _month_start(now: Optional[datetime] = None) -> datetime:
    now = now or datetime.now(timezone.utc)
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


async def _usage_report(db: Any, team_id: Optional[int], limit: int) -> dict:
    since = _month_start()
    summary = await db.fetchrow(_SUMMARY_SQL, team_id, since)
    recent = await db.fetch(_RECENT_SQL, team_id, limit, None)
    by_model = await db.fetch(_BY_MODEL_SQL, team_id, since)
    daily = await db.fetch(_DAILY_SQL, team_id)
    return {
        "month": current_month(),
        "summary": dict(summary),
        "by_model": [dict(r) for r in by_model],
        "daily": [dict(r) for r in daily],
        "recent": [dict(r) for r in recent],
    }


def _clamp(limit: int) -> int:
    return min(max(limit, 1), MAX_ROWS)


@router.get("/")
async def root() -> RedirectResponse:
    return RedirectResponse("/ui/")


@router.get("/api/status")
async def status(request: Request) -> dict:
    """Public, secret-free description of what this deployment runs."""
    st = request.app.state
    settings = st.settings
    cache = getattr(st, "cache", None)
    return {
        "pii_mode": settings.pii_mode,
        "embed_backend": settings.embed_backend,
        "cache_enabled": settings.cache_enabled,
        "semantic_cache": bool(cache is not None and cache.semantic is not None),
        "semantic_threshold": settings.semantic_threshold,
        "cache_ttl_seconds": settings.cache_ttl_seconds,
        "tiers": list(st.router.tiers),
        "docs_enabled": settings.docs_enabled,
    }


@router.get("/api/me")
async def me(
    request: Request,
    limit: int = 50,
    auth: AuthContext = Depends(authenticate),
) -> dict:
    """Everything the gateway knows about the caller's team, for the key it presents."""
    st = request.app.state
    spent = float(await st.redis.get(spend_key(auth.team_id)) or 0)
    budget = float(auth.budget_usd)
    report = await _usage_report(st.db, auth.team_id, _clamp(limit))
    return {
        "team": {
            "id": auth.team_id,
            "name": auth.team_name,
            "key_id": auth.key_id,
            "rate_limit_rpm": auth.rpm,
            "burst": auth.burst,
            "monthly_budget_usd": budget,
            "pii_action": auth.pii_action,
            "output_action": auth.output_action,
        },
        "spend": {
            "month": current_month(),
            "spent_usd": spent,
            "budget_usd": budget,
            "remaining_usd": max(budget - spent, 0.0),
            "percent": round(100 * spent / budget, 1) if budget > 0 else 100.0,
        },
        **report,
    }


@admin_router.get("/overview")
async def admin_overview(request: Request, limit: int = 50) -> dict:
    """Gateway-wide usage, per-team spend against budget, and the routing config."""
    st = request.app.state
    report = await _usage_report(st.db, None, _clamp(limit))
    teams = [dict(r) for r in await st.db.fetch(_BY_TEAM_SQL, _month_start())]
    if teams:
        live = await st.redis.mget([spend_key(t["id"]) for t in teams])
        for team, value in zip(teams, live):
            team["spent_usd"] = float(value or 0)
    cfg = st.models_config
    return {
        **report,
        "teams": teams,
        "config": {
            "strong_threshold": st.router.strong_threshold,
            "tiers": st.router.tiers,
            "models": {
                alias: {"provider": m.provider, "model_id": m.model_id}
                for alias, m in cfg.models.items()
            },
            # base URLs only: api_key_env names a variable, never its value
            "providers": {name: {"base_url": p.base_url} for name, p in cfg.providers.items()},
        },
    }


@admin_router.get("/requests")
async def admin_requests(
    request: Request,
    limit: int = 100,
    team_id: Optional[int] = None,
    request_id: Optional[str] = None,
) -> list[dict]:
    rows = await request.app.state.db.fetch(_RECENT_SQL, team_id, _clamp(limit), request_id)
    return [dict(r) for r in rows]


@admin_router.get("/keys")
async def admin_keys(request: Request, team_id: Optional[int] = None) -> list[dict]:
    """Key metadata only: the key itself is shown once, when it is created."""
    rows = await request.app.state.db.fetch(
        "SELECT k.id, k.team_id, t.name AS team_name, k.key_prefix, k.active, k.created_at "
        "FROM api_keys k JOIN teams t ON t.id = k.team_id "
        "WHERE ($1::int IS NULL OR k.team_id = $1) ORDER BY k.id DESC LIMIT 500",
        team_id,
    )
    return [dict(r) for r in rows]
