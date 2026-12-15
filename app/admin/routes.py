import hashlib
import json
import secrets
from decimal import Decimal
from typing import Literal, Optional

import asyncpg
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, Field

from app.audit import audit_now, verify_chain
from app.auth import generate_key, hash_key, key_prefix
from app.budget import reseed_spend
from app.cache.service import purge_team_cache
from app.config import Settings
from app.prompts import MAX_TEXT_CHARS, NAME_PATTERN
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
OutputAction = Literal["off", "flag", "redact", "replace"]

# Audit actor for admin endpoints. There is one shared admin token, so all
# admin actions share one identity.
ADMIN_ACTOR = "admin"


def _as_strings(values: dict) -> dict[str, str]:
    """Audit details as strings: exact (no float re-formatting) and hash-stable."""
    return {name: str(value) for name, value in values.items()}


class TeamCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    monthly_budget_usd: Decimal = Field(ge=0)
    rate_limit_rpm: int = Field(gt=0)
    burst: int = Field(gt=0)
    pii_action: PiiAction = "mask"
    output_action: OutputAction = "flag"


class TeamUpdate(BaseModel):
    monthly_budget_usd: Optional[Decimal] = Field(default=None, ge=0)
    rate_limit_rpm: Optional[int] = Field(default=None, gt=0)
    burst: Optional[int] = Field(default=None, gt=0)
    pii_action: Optional[PiiAction] = None
    output_action: Optional[OutputAction] = None


class PromptCreate(BaseModel):
    name: str = Field(pattern=NAME_PATTERN)
    text: str = Field(min_length=1, max_length=MAX_TEXT_CHARS)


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
    audit = getattr(state, "audit", None)
    return {
        "usage": usage.stats() if usage is not None else None,
        "audit": audit.stats() if audit is not None else None,
    }


@router.get("/audit/verify")
async def audit_verify(request: Request) -> dict:
    """Walk the hash chain. Save head_hash outside the DB as your anchor."""
    return await verify_chain(request.app.state.log_pool)


@router.get("/audit")
async def audit_list(
    request: Request,
    limit: int = 50,
    event: Optional[str] = None,
) -> list[dict]:
    limit = min(max(limit, 1), 500)
    rows = await request.app.state.log_pool.fetch(
        "SELECT id, ts, actor, event, details FROM audit_log "
        "WHERE ($1::text IS NULL OR event = $1) ORDER BY id DESC LIMIT $2",
        event,
        limit,
    )
    return [
        {
            "id": r["id"],
            "ts": r["ts"].isoformat(),
            "actor": r["actor"],
            "event": r["event"],
            "details": json.loads(r["details"]),
        }
        for r in rows
    ]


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
                (name, monthly_budget_usd, rate_limit_rpm, burst, pii_action,
                 output_action)
            VALUES ($1, $2, $3, $4, $5, $6)
            RETURNING id, name, monthly_budget_usd, rate_limit_rpm, burst,
                      pii_action, output_action, created_at
            """,
            team.name,
            team.monthly_budget_usd,
            team.rate_limit_rpm,
            team.burst,
            team.pii_action,
            team.output_action,
        )
    except asyncpg.UniqueViolationError as exc:
        raise HTTPException(
            status_code=409,
            detail=f"Team {team.name!r} already exists.",
        ) from exc
    await audit_now(
        ADMIN_ACTOR,
        "team_created",
        {"team_id": row["id"], **_as_strings(team.model_dump())},
    )
    return dict(row)


_INSERT_PROMPT = """
    INSERT INTO prompts (name, version, text)
    SELECT $1, COALESCE(MAX(version), 0) + 1, $2 FROM prompts WHERE name = $1
    RETURNING version, created_at
"""


@router.post("/prompts")
async def create_prompt(prompt: PromptCreate, request: Request) -> dict:
    """Store a new version of a prompt. Versions are never edited."""
    db = request.app.state.db
    for attempt in range(2):  # two concurrent creates can pick the same version
        try:
            row = await db.fetchrow(_INSERT_PROMPT, prompt.name, prompt.text)
            break
        except asyncpg.UniqueViolationError as exc:
            if attempt:
                raise HTTPException(
                    status_code=409,
                    detail=f"Concurrent update of prompt {prompt.name!r}; retry.",
                ) from exc
    store = getattr(request.app.state, "prompts", None)
    if store is not None:
        store.forget(prompt.name)  # "latest" moves now, not after the cache TTL
    await audit_now(
        ADMIN_ACTOR,
        "prompt_created",
        {
            "name": prompt.name,
            "version": row["version"],
            "chars": len(prompt.text),
            # identifies the exact text without copying it into the audit log
            "text_sha256": hashlib.sha256(prompt.text.encode()).hexdigest(),
        },
    )
    return {
        "name": prompt.name,
        "version": row["version"],
        "ref": f"{prompt.name}@v{row['version']}",
        "created_at": row["created_at"],
    }


@router.patch("/teams/{team_id}")
async def update_team(
    team_id: int,
    team: TeamUpdate,
    request: Request,
) -> dict:
    if not team.model_dump(exclude_none=True):
        raise HTTPException(status_code=422, detail="Provide at least one field to update.")

    row = await request.app.state.db.fetchrow(
        """
        UPDATE teams
        SET monthly_budget_usd = COALESCE($2, monthly_budget_usd),
            rate_limit_rpm = COALESCE($3, rate_limit_rpm),
            burst = COALESCE($4, burst),
            pii_action = COALESCE($5, pii_action),
            output_action = COALESCE($6, output_action)
        WHERE id = $1
        RETURNING id, name, monthly_budget_usd, rate_limit_rpm, burst,
                  pii_action, output_action, created_at
        """,
        team_id,
        team.monthly_budget_usd,
        team.rate_limit_rpm,
        team.burst,
        team.pii_action,
        team.output_action,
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
    if team.output_action is not None:
        # Cached answers were stored under the old policy and cache hits are
        # not re-scanned, so drop them.
        await purge_team_cache(request.app, team_id)
    await audit_now(
        ADMIN_ACTOR,
        "team_updated",
        {"team_id": team_id, "changes": _as_strings(team.model_dump(exclude_none=True))},
    )
    return dict(row)


@router.get("/teams")
async def list_teams(request: Request) -> list[dict]:
    rows = await request.app.state.db.fetch(
        """
        SELECT id, name, monthly_budget_usd, rate_limit_rpm, burst,
               pii_action, output_action, created_at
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
    # Never the key itself: id, team and the public prefix only.
    await audit_now(
        ADMIN_ACTOR,
        "key_created",
        {"key_id": row["id"], "team_id": row["team_id"], "prefix": row["key_prefix"]},
    )
    return {**dict(row), "key": key}


@router.delete("/keys/{key_id}")
async def deactivate_key(key_id: int, request: Request) -> dict[str, object]:
    row = await request.app.state.db.fetchrow(
        """
        UPDATE api_keys
        SET active = FALSE
        WHERE id = $1
        RETURNING id, team_id, key_prefix, key_hash
        """,
        key_id,
    )
    if row is None:
        raise HTTPException(status_code=404, detail="API key not found.")

    await request.app.state.redis.delete(f"auth:{row['key_hash']}")
    await audit_now(
        ADMIN_ACTOR,
        "key_revoked",
        {"key_id": row["id"], "team_id": row["team_id"], "prefix": row["key_prefix"]},
    )
    return {"id": row["id"], "active": False}


@router.delete("/cache")
async def purge_cache(
    request: Request,
    team_id: int | None = None,
    everything: bool = False,
) -> dict[str, int | str]:
    if team_id is None and not everything:
        raise HTTPException(400, "give team_id or everything=true")

    semantic_deleted: int | str
    if everything:
        redis, cache = request.app.state.redis, request.app.state.cache
        exact_deleted = 0
        async for key in redis.scan_iter(match="cache:exact:*", count=500):
            exact_deleted += await redis.delete(key)
        if cache.semantic is not None:
            await cache.semantic.purge_all()
        semantic_deleted = "all"
    else:
        assert team_id is not None
        exact_deleted, semantic_deleted = await purge_team_cache(request.app, team_id)

    await audit_now(
        ADMIN_ACTOR,
        "cache_purged",
        {
            "scope": "everything" if everything else f"team:{team_id}",
            "exact_deleted": exact_deleted,
            "semantic_deleted": semantic_deleted,
        },
    )
    return {
        "exact_deleted": exact_deleted,
        "semantic_deleted": semantic_deleted,
    }