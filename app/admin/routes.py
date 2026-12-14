import secrets
from decimal import Decimal
from typing import Literal, Optional

import asyncpg
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, Field

from app.auth import generate_key, hash_key, key_prefix
from app.budget import reseed_spend
from app.config import Settings
from app.router.classifier import classify_request


def require_admin_token(
    x_admin_token: Optional[str] = Header(default=None, alias="X-Admin-Token"),
) -> None:
    expected_token = Settings().admin_token
    if not expected_token:
        raise HTTPException(
            status_code=503,
            detail="ADMIN_TOKEN is not configured.",
        )
    if x_admin_token is None or not secrets.compare_digest(
        x_admin_token.encode("utf-8"),
        expected_token.encode("utf-8"),
    ):
        raise HTTPException(status_code=401, detail="Missing or invalid admin token.")


PiiAction = Literal["mask", "block", "log_only"]


class TeamCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    monthly_budget_usd: Decimal = Field(ge=0)
    rate_limit_rpm: int = Field(gt=0)
    burst: int = Field(gt=0)
    pii_action: PiiAction = "mask"


class TeamUpdate(BaseModel):
    monthly_budget_usd: Optional[Decimal] = Field(default=None, ge=0)
    rate_limit_rpm: Optional[int] = Field(default=None, gt=0)
    burst: Optional[int] = Field(default=None, gt=0)
    pii_action: Optional[PiiAction] = None


router = APIRouter(
    prefix="/admin",
    tags=["admin"],
    dependencies=[Depends(require_admin_token)],
)


@router.post("/route-preview")
async def route_preview(payload: dict, request: Request) -> dict:
    decision = classify_request(
        payload,
        request.app.state.router.strong_threshold,
    )
    return {
        "tier": decision.tier,
        "score": decision.score,
        "reasons": decision.reasons,
    }


@router.get("/providers")
async def list_providers(request: Request) -> dict:
    gateway_router = request.app.state.router
    now = gateway_router.executor.clock()
    penalties = {
        alias: round(until - now, 1)
        for alias, until in gateway_router.executor.penalty.items()
        if until > now
    }
    return {
        "breakers": gateway_router.breakers.snapshot(),
        "penalties": penalties,
    }


@router.post("/providers/{name}/reset")
async def reset_provider(name: str, request: Request) -> dict[str, bool]:
    gateway_router = request.app.state.router
    try:
        gateway_router.breakers.get(name).reset()
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Unknown provider.") from exc
    for alias, provider in gateway_router.alias_provider.items():
        if provider == name:
            gateway_router.executor.penalty.pop(alias, None)
    return {"ok": True}


@router.get("/logging")
async def logging_stats(request: Request) -> dict:
    """Health of the background writers: queue depth, written/dropped/lost counts."""
    state = request.app.state
    usage = getattr(state, "usage", None)
    audit = getattr(state, "audit", None)  # audit writer arrives in Step 5
    return {
        "usage": usage.stats() if usage is not None else None,
        "audit": audit.stats() if audit is not None else None,
    }


@router.post("/spend/reseed")
async def reseed_spend_counters(request: Request) -> dict[str, int]:
    """Recreate missing Redis spend counters from usage_logs (e.g. after a Redis outage)."""
    state = request.app.state
    return {"seeded": await reseed_spend(state.db, state.redis)}


@router.post("/teams")
async def create_team(team: TeamCreate, request: Request) -> dict:
    try:
        row = await request.app.state.db.fetchrow(
            """
            INSERT INTO teams
                (name, monthly_budget_usd, rate_limit_rpm, burst, pii_action)
            VALUES ($1, $2, $3, $4, $5)
            RETURNING id, name, monthly_budget_usd, rate_limit_rpm, burst,
                      pii_action, created_at
            """,
            team.name,
            team.monthly_budget_usd,
            team.rate_limit_rpm,
            team.burst,
            team.pii_action,
        )
    except asyncpg.UniqueViolationError as exc:
        raise HTTPException(
            status_code=409,
            detail=f"Team {team.name!r} already exists.",
        ) from exc
    return dict(row)


@router.patch("/teams/{team_id}")
async def update_team(
    team_id: int,
    team: TeamUpdate,
    request: Request,
) -> dict:
    if all(
        value is None
        for value in (
            team.monthly_budget_usd,
            team.rate_limit_rpm,
            team.burst,
            team.pii_action,
        )
    ):
        raise HTTPException(status_code=422, detail="Provide at least one field to update.")

    row = await request.app.state.db.fetchrow(
        """
        UPDATE teams
        SET monthly_budget_usd = COALESCE($2, monthly_budget_usd),
            rate_limit_rpm = COALESCE($3, rate_limit_rpm),
            burst = COALESCE($4, burst),
            pii_action = COALESCE($5, pii_action)
        WHERE id = $1
        RETURNING id, name, monthly_budget_usd, rate_limit_rpm, burst,
                  pii_action, created_at
        """,
        team_id,
        team.monthly_budget_usd,
        team.rate_limit_rpm,
        team.burst,
        team.pii_action,
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Team not found.")

    key_rows = await request.app.state.db.fetch(
        "SELECT key_hash FROM api_keys WHERE team_id = $1",
        team_id,
    )
    cache_keys = [f"auth:{key_row['key_hash']}" for key_row in key_rows]
    if cache_keys:
        await request.app.state.redis.delete(*cache_keys)
    return dict(row)


@router.get("/teams")
async def list_teams(request: Request) -> list[dict]:
    rows = await request.app.state.db.fetch(
        """
        SELECT id, name, monthly_budget_usd, rate_limit_rpm, burst,
               pii_action, created_at
        FROM teams
        ORDER BY id
        """
    )
    return [dict(row) for row in rows]


@router.post("/teams/{team_id}/keys")
async def create_team_key(team_id: int, request: Request) -> dict:
    key = generate_key()
    row = await request.app.state.db.fetchrow(
        """
        INSERT INTO api_keys (team_id, key_prefix, key_hash)
        SELECT $1, $2, $3
        WHERE EXISTS (SELECT 1 FROM teams WHERE id = $1)
        RETURNING id, team_id, key_prefix, active
        """,
        team_id,
        key_prefix(key),
        hash_key(key),
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Team not found.")
    return {**dict(row), "key": key}


@router.delete("/keys/{key_id}")
async def deactivate_key(key_id: int, request: Request) -> dict[str, object]:
    row = await request.app.state.db.fetchrow(
        """
        UPDATE api_keys
        SET active = FALSE
        WHERE id = $1
        RETURNING id, key_hash
        """,
        key_id,
    )
    if row is None:
        raise HTTPException(status_code=404, detail="API key not found.")

    await request.app.state.redis.delete(f"auth:{row['key_hash']}")
    return {"id": row["id"], "active": False}


@router.delete("/cache")
async def purge_cache(
    request: Request,
    team_id: int | None = None,
    everything: bool = False,
) -> dict[str, int | str]:
    if team_id is None and not everything:
        raise HTTPException(400, "give team_id or everything=true")

    redis = request.app.state.redis
    cache = request.app.state.cache
    pattern = "cache:exact:*" if everything else f"cache:exact:{team_id}:*"
    exact_deleted = 0
    async for key in redis.scan_iter(match=pattern, count=500):
        exact_deleted += await redis.delete(key)

    semantic_deleted: int | str = 0
    if cache.semantic is not None:
        if everything:
            await cache.semantic.purge_all()
            semantic_deleted = "all"
        else:
            assert team_id is not None
            semantic_deleted = await cache.semantic.count_team(team_id)
            await cache.semantic.purge_team(team_id)
    elif everything:
        semantic_deleted = "all"

    return {
        "exact_deleted": exact_deleted,
        "semantic_deleted": semantic_deleted,
    }