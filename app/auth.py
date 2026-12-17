import asyncio
import hashlib
import logging
import secrets
from decimal import Decimal

from fastapi import Request
from pydantic import BaseModel, ValidationError

from app.db import DB_UNAVAILABLE, bounded
from app.errors import OpenAIAPIError
from app.telemetry import stage

log = logging.getLogger("gateway.auth")

# A key lookup that takes longer than this is treated as "database away".
# Without it a frozen database (connections hang, not refused) would hang
# every request whose key is not in the 60 s auth cache.
AUTH_DB_TIMEOUT_S = 5.0
AUTH_DB_RETRY_DELAY_S = 0.5  # one retry: a serverless database may be waking up
AUTH_RETRY_AFTER_S = 2


def generate_key() -> str:
    return "gw_" + secrets.token_urlsafe(32)


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def key_prefix(key: str) -> str:
    return key[:8]


class AuthContext(BaseModel):
    team_id: int
    key_id: int
    team_name: str
    rpm: int
    burst: int
    budget_usd: Decimal
    pii_action: str
    output_action: str = "flag"


def _unauthorized() -> OpenAIAPIError:
    return OpenAIAPIError(
        status=401,
        message="Invalid or missing API key.",
        type="authentication_error",
        code="invalid_api_key",
    )


def _db_unavailable() -> OpenAIAPIError:
    return OpenAIAPIError(
        status=503,
        message="Key verification is temporarily unavailable. Retry shortly.",
        type="server_error",
        code="db_unavailable",
        headers={"Retry-After": str(AUTH_RETRY_AFTER_S)},
    )


async def authenticate(request: Request) -> AuthContext:
    with stage("auth"):
        authorization = request.headers.get("authorization")
        parts = authorization.split() if authorization is not None else []
        if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1]:
            raise _unauthorized()

        hashed_key = hash_key(parts[1])
        cache_key = f"auth:{hashed_key}"
        redis = request.app.state.redis
        cached = await redis.get(cache_key)
        if cached == "invalid" or cached == b"invalid":
            raise _unauthorized()

        if cached is not None:
            try:
                return _remember(request, AuthContext.model_validate_json(cached))
            except ValidationError:
                await redis.delete(cache_key)

        try:
            row = await fetch_key_row(request.app.state.db, hashed_key)
        except DB_UNAVAILABLE as exc:
            log.warning("key lookup failed, database unavailable: %s", type(exc).__name__)
            raise _db_unavailable() from exc
        if row is None:
            await redis.set(cache_key, "invalid", ex=10)
            raise _unauthorized()

        context = AuthContext.model_validate(dict(row))
        await redis.set(cache_key, context.model_dump_json(), ex=60)
        return _remember(request, context)


async def fetch_key_row(db, hashed_key: str):
    """The key's team row; one retry on transient errors (cold serverless DB).
    Each attempt is bounded, because a frozen database hangs instead of refusing."""
    for attempt in (1, 2):
        try:
            return await bounded(_lookup(db, hashed_key), AUTH_DB_TIMEOUT_S)
        except DB_UNAVAILABLE:
            if attempt == 2:
                raise
            await asyncio.sleep(AUTH_DB_RETRY_DELAY_S)


async def _lookup(db, hashed_key: str):
    return await db.fetchrow(
        """
        SELECT api_keys.team_id AS team_id,
               api_keys.id AS key_id,
               teams.name AS team_name,
               teams.rate_limit_rpm AS rpm,
               teams.burst AS burst,
               teams.monthly_budget_usd AS budget_usd,
               teams.pii_action AS pii_action,
               teams.output_action AS output_action
        FROM api_keys
        JOIN teams ON teams.id = api_keys.team_id
        WHERE api_keys.key_hash = $1 AND api_keys.active = TRUE
        """,
        hashed_key,
    )


def _remember(request: Request, context: AuthContext) -> AuthContext:
    """Tag the request with who made it, for the usage log."""
    request.state.team_id = context.team_id
    request.state.key_id = context.key_id
    return context
