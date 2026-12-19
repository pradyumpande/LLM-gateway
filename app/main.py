from contextlib import AsyncExitStack, asynccontextmanager
import asyncio
import json
import logging
import math
import os
import time
from dataclasses import replace
from decimal import Decimal
from typing import Any, AsyncGenerator

import httpx
from fastapi import BackgroundTasks, Depends, FastAPI, Request, Response
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict
from qdrant_client import AsyncQdrantClient

from app import db, redis_client
from app.admin.routes import router as admin_router
from app.audit import AuditWriter, audit, set_writer
from app.auth import AuthContext, authenticate
from app.budget import check_budget, current_month, record_spend, reseed_spend
from app.cache.embedder import FastEmbedEmbedder, GeminiEmbedder
from app.cache.policy import build_cache_info
from app.cache.semantic import SemanticCache, collection_name
from app.cache.service import CacheService, cleanup_loop, materialise
from app.config import (
    Settings,
    load_models_config,
    validate_config,
)
from app.errors import OpenAIAPIError, openai_error
from app.guardrails.output import apply_output_policy, load_output_rules
from app.guardrails.pii import build_analyzer
from app.middleware import ObservabilityMiddleware
from app.prompts import InvalidPromptRef, PromptStore
from app.guardrails.pipeline import run_input_guardrails
from app.providers.base import ProviderError
from app.ratelimit import check_rate_limit
from app.router import ModelNotFound, Router
from app.router.errors import AllProvidersFailed
from app.router.helpers import all_failed_response, extract_usage, note_attempts
from app.router.streaming import stream_response
from app.telemetry import setup_tracing, stage
from app import ui
from app.usage.logger import UsageLogger
from app.usage.pricing import cost_usd


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    model: str
    messages: list[dict]
    stream: bool = False


PII_WARMUP_TEXT = "warm up 98765 43210 warmup@example.com"
PII_WARMUP_TIMEOUT_S = 30.0
QDRANT_STARTUP_ATTEMPTS = 5
QDRANT_RETRY_DELAY_S = 2.0


async def _drain_bg_tasks(tasks: set[asyncio.Task], timeout: float = 5.0) -> None:
    """Give in-flight stream finalizers a moment to finish (they log usage)."""
    if tasks:
        await asyncio.wait(tuple(tasks), timeout=timeout)


async def _cancel_task(task: asyncio.Task) -> None:
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    settings = Settings()
    if not settings.database_url:
        raise RuntimeError("DATABASE_URL must be set before the gateway can start.")
    if not settings.redis_url:
        raise RuntimeError("REDIS_URL must be set before the gateway can start.")

    models_config = load_models_config(settings.models_config_path)
    provider_env = dict(os.environ)
    for provider in models_config.providers.values():
        if provider.api_key_env not in provider_env:
            configured_key = getattr(
                settings,
                provider.api_key_env.lower(),
                None,
            )
            if configured_key is not None:
                provider_env[provider.api_key_env] = configured_key
    models_config = validate_config(models_config, provider_env)
    output_rules = load_output_rules(settings.output_rules_path)

    # Everything registered on the stack is closed in reverse order on shutdown,
    # even if startup fails halfway. Resulting shutdown order:
    #   stream finalizers -> cache cleanup -> qdrant -> usage writer
    #   -> audit writer -> log pool -> redis -> main db pool -> http client
    async with AsyncExitStack() as stack:
        if tracer_provider is not None:
            stack.callback(tracer_provider.force_flush)  # export pending spans on exit
        client = await stack.enter_async_context(httpx.AsyncClient())
        app.state.http_client = client
        app.state.db = None
        app.state.log_pool = None
        app.state.usage = None
        app.state.audit = None
        app.state.redis = None
        app.state.analyzer = None
        app.state.cache = None
        app.state.prompts = None
        app.state.settings = settings
        app.state.models_config = models_config
        app.state.output_rules = output_rules
        app.state.router = Router(
            models_config,
            settings,
            client,
            provider_env,
        )
        app.state.bg_tasks = set()

        db_pool = await db.create_pool(
            settings.database_url, max_size=settings.db_pool_max, pooler=settings.db_pooler
        )
        stack.push_async_callback(db_pool.close)
        redis_connection = redis_client.create_client(settings.redis_url)
        stack.push_async_callback(redis_connection.aclose)
        await redis_connection.ping()
        try:
            seeded = await reseed_spend(db_pool, redis_connection)
            logger.info("Reseeded %d spend counters from usage_logs", seeded)
        except Exception:
            logger.error("Spend reseed failed; counters start from Redis as-is", exc_info=True)

        # Separate small pool for background writes (usage + audit), so slow log
        # inserts can never starve auth/budget queries of connections.
        log_pool = await db.create_pool(
            settings.database_url, max_size=settings.log_pool_max, pooler=settings.db_pooler
        )
        stack.push_async_callback(log_pool.close)
        audit_writer = AuditWriter(log_pool, settings)
        audit_writer.start()
        set_writer(audit_writer)
        stack.callback(set_writer, None)
        stack.push_async_callback(audit_writer.stop, 10)  # runs after usage.stop
        usage = UsageLogger(log_pool, settings)
        usage.start()
        stack.push_async_callback(usage.stop, 10)

        analyzer = await asyncio.to_thread(build_analyzer, settings.pii_mode)
        # The email makes Presidio build tldextract's suffix trie now. Built lazily,
        # the first concurrent requests all race to build it and hold the GIL for seconds.
        # Bounded: a warmup stuck on the network must not keep the pod unready forever.
        try:
            await asyncio.wait_for(
                asyncio.to_thread(
                    analyzer.analyze,
                    text=PII_WARMUP_TEXT,
                    language="en",
                    entities=settings.pii_entities,
                ),
                PII_WARMUP_TIMEOUT_S,
            )
        except Exception:
            logger.error("PII analyzer warmup failed; first requests may be slow", exc_info=True)
        app.state.db = db_pool
        app.state.prompts = PromptStore(db_pool)
        app.state.log_pool = log_pool
        app.state.usage = usage
        app.state.audit = audit_writer
        app.state.redis = redis_connection
        app.state.analyzer = analyzer
        # Semantic cache fails open: no working embedder or Qdrant -> exact cache only.
        embedder = None
        semantic_enabled = settings.semantic_enabled
        if semantic_enabled:
            try:
                if settings.embed_backend == "gemini":
                    embedder = GeminiEmbedder(
                        settings.gemini_api_key or "",
                        settings.gemini_embed_model,
                        settings.gemini_embed_dim,
                    )
                    stack.push_async_callback(embedder.aclose)
                else:
                    embedder = await asyncio.to_thread(
                        FastEmbedEmbedder,
                        settings.embed_model,
                        settings.fastembed_cache_dir,
                    )
                vector = await asyncio.wait_for(embedder.embed("warm up"), 15)
                if len(vector) != embedder.dim:
                    raise RuntimeError("embedding dimension mismatch")
            except Exception:
                logger.error("embedder unavailable at startup: semantic cache DISABLED", exc_info=True)
                semantic_enabled = False

        semantic = None
        if semantic_enabled:
            qdrant_client = AsyncQdrantClient(
                url=settings.qdrant_url,
                api_key=settings.qdrant_api_key or None,
                timeout=5,
            )
            stack.push_async_callback(qdrant_client.close)
            # embedder.name, not EMBED_MODEL: it names the collection, and vectors
            # from different models (or dimensions) must never share one.
            semantic = SemanticCache(
                qdrant_client,
                collection_name(embedder.name),
                embedder.dim,
                settings.semantic_threshold,
                settings.cache_ttl_seconds,
                embedder.name,
            )
            for attempt in range(QDRANT_STARTUP_ATTEMPTS):  # Qdrant may still be starting
                try:
                    await semantic.ensure_collection()
                    break
                except Exception:
                    if attempt == QDRANT_STARTUP_ATTEMPTS - 1:
                        logger.error(
                            "Qdrant unavailable: semantic cache DISABLED; exact cache only",
                            exc_info=True,
                        )
                        semantic = None
                    else:
                        await asyncio.sleep(QDRANT_RETRY_DELAY_S)

        app.state.cache = CacheService(
            app.state.redis,
            semantic,
            embedder,
            ttl_s=settings.cache_ttl_seconds,
            max_bytes=settings.cache_max_bytes,
            lookup_timeout_s=settings.cache_lookup_timeout_s,
        )
        if semantic is not None:
            cleanup_task = asyncio.create_task(
                cleanup_loop(semantic, settings.cache_cleanup_interval_s)
            )
            stack.push_async_callback(_cancel_task, cleanup_task)

        # Registered last, so it runs first: finalizers still need the writers.
        stack.push_async_callback(_drain_bg_tasks, app.state.bg_tasks)
        yield

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
_boot_settings = Settings()
app = FastAPI(
    title="LLM Gateway",
    lifespan=lifespan,
    # DOCS_ENABLED=false hides /docs and /openapi.json on a public deployment.
    docs_url="/docs" if _boot_settings.docs_enabled else None,
    redoc_url=None,
    openapi_url="/openapi.json" if _boot_settings.docs_enabled else None,
)
app.add_middleware(ObservabilityMiddleware)
# Added after the middleware, so the OTel server span is the outer layer and is
# already active when ObservabilityMiddleware reads the trace id.
tracer_provider = setup_tracing(app, _boot_settings)
app.include_router(admin_router)
app.include_router(ui.router)
app.include_router(ui.admin_router)
app.mount("/ui", StaticFiles(directory=ui.STATIC_DIR, html=True), name="ui")
logger = logging.getLogger(__name__)


def _error_response(
    status_code: int,
    message: str,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    return openai_error(
        status_code,
        message,
        "provider_error",
        status_code,
        headers=headers,
    )


def _finish_chat_response(
    result: Any,
    response: Response,
    auth: AuthContext,
    model: str,
    prompt_tokens: int | None = None,
    completion_tokens: int | None = None,
    cost: Decimal | None = Decimal(0),
    cache_status: str = "not_checked",
    saved_usd: Decimal | float = Decimal(0),
) -> Any:
    cost_value = "unknown" if cost is None else format(cost, "f")
    saved_value = format(Decimal(str(saved_usd)), "f")
    print(
        json.dumps(
            {
                "team": auth.team_name,
                "model": model,
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "cost_usd": cost_value,
                "cache_status": cache_status,
                "saved_usd": saved_value,
            },
            separators=(",", ":"),
        )
    )
    target_response = result if isinstance(result, Response) else response
    target_response.headers["X-Team"] = auth.team_name
    target_response.headers.setdefault("X-Cost", cost_value)
    return result


@app.post("/v1/chat/completions")
async def chat_completions(
    request: Request,
    req: ChatRequest,
    response: Response,
    background_tasks: BackgroundTasks,
    auth: AuthContext = Depends(authenticate),
) -> Any:
    t0 = time.perf_counter()
    st = request.state  # annotations read by ObservabilityMiddleware
    st.model_requested = req.model
    st.stream = req.stream
    response.headers["X-RateLimit-Limit"] = str(auth.rpm)
    try:
        allowed, retry_after_ms = await check_rate_limit(request.app.state.redis, auth)
    except Exception:
        logger.exception(
            "Rate limiter unavailable; allowing request (fail-open). request_id=%s",
            st.request_id,
        )
    else:
        if not allowed:
            rate_limit_response = openai_error(
                429,
                "Rate limit exceeded.",
                "rate_limit_error",
                "rate_limit_exceeded",
            )
            rate_limit_response.headers["Retry-After"] = str(
                math.ceil(retry_after_ms / 1000)
            )
            rate_limit_response.headers["X-RateLimit-Limit"] = str(auth.rpm)
            return _finish_chat_response(
                rate_limit_response, response, auth, req.model
            )

    month = current_month()
    budget_available, _, _ = await check_budget(
        request.app.state.redis,
        auth,
        month,
    )
    if not budget_available:
        return _finish_chat_response(
            openai_error(
                429,
                "Monthly budget exceeded for this team.",
                "budget_error",
                "budget_exceeded",
            ),
            response,
            auth,
            req.model,
        )

    # Streamed bytes can't be taken back, so teams whose policy rewrites output
    # may not stream (otherwise stream:true would bypass the scan).
    if req.stream and auth.output_action in ("redact", "replace"):
        return _finish_chat_response(
            openai_error(
                400,
                "This team's output policy requires non-streaming responses.",
                "invalid_request_error",
                "streaming_disabled_by_policy",
            ),
            response,
            auth,
            req.model,
        )

    payload = req.model_dump(exclude_none=True)
    # "prompt" is a gateway field: it never reaches the provider.
    prompt = None
    ref = payload.pop("prompt", None)
    if ref is not None:
        try:
            with stage("prompt.resolve"):
                prompt = await request.app.state.prompts.resolve(ref)
        except InvalidPromptRef as exc:
            return _finish_chat_response(
                openai_error(400, str(exc), "invalid_request_error", "invalid_prompt_ref"),
                response, auth, req.model,
            )
        except db.DB_UNAVAILABLE as exc:
            logger.warning("prompt lookup failed, database unavailable: %s", type(exc).__name__)
            return _finish_chat_response(
                openai_error(
                    503,
                    "Prompt lookup is temporarily unavailable. Retry shortly.",
                    "server_error",
                    "prompt_store_unavailable",
                    headers={"Retry-After": "5"},
                ),
                response, auth, req.model,
            )
        if prompt is None:
            return _finish_chat_response(
                openai_error(404, f"Prompt {ref!r} not found.", "invalid_request_error", "prompt_not_found"),
                response, auth, req.model,
            )
        st.prompt_ref = prompt.ref

    guard = await run_input_guardrails(payload, auth, request.app.state)
    st.pii_found = guard.pii_total > 0
    st.injection_flag = guard.injection_flagged
    if auth.pii_action == "mask" and guard.pii_total:
        st.pii_masked_count = guard.pii_total
    if auth.pii_action == "log_only" and guard.pii_total:
        logger.info(
            "PII detected; passing original content per team policy. "
            "request_id=%s counts=%s",
            st.request_id,
            guard.pii_counts,
        )

    if guard.injection_flagged:
        logger.warning(
            "Prompt-injection signal request_id=%s score=%s rules=%s",
            st.request_id,
            guard.injection_score,
            guard.injection_rules,
        )
    if guard.block:
        if (
            guard.block_status is None
            or guard.block_message is None
            or guard.block_code is None
        ):
            raise RuntimeError("Blocked guardrail result is missing response details.")
        await audit(
            request.app.state.db,
            f"team:{auth.team_id}",
            "guardrail_block",
            {
                "code": guard.block_code,
                "pii": guard.pii_counts,
                "injection_rules": guard.injection_rules,
            },
        )
        return _finish_chat_response(
            openai_error(
                guard.block_status,
                guard.block_message,
                "invalid_request_error",
                guard.block_code,
            ),
            response,
            auth,
            req.model,
        )

    payload = guard.payload
    if prompt is not None:
        # Added after the input guardrails: admin-written text is trusted, so it
        # is neither scanned nor masked. It still feeds routing and the cache
        # key (context_hash), so a new prompt version misses the cache.
        payload["messages"] = [{"role": "system", "content": prompt.text}, *payload["messages"]]

    settings = request.app.state.settings
    router: Router = request.app.state.router
    try:
        with stage("route.plan", requested=req.model):
            plan = router.plan(payload, st.request_id)
    except ModelNotFound as exc:
        return _finish_chat_response(
            openai_error(
                404,
                str(exc),
                "invalid_request_error",
                "model_not_found",
                headers=dict(response.headers),
            ),
            response,
            auth,
            req.model,
        )

    st.variant = plan.variant

    # Only route to aliases whose cost we can record. Unpriced aliases are
    # skipped inside a tier; if nothing priced is left, fail before any
    # provider call so spend is never untracked.
    pricing_errors: dict[str, str] = {}
    for alias in plan.candidates:
        try:
            cost_usd(alias, 0, 0)
        except ValueError as exc:
            pricing_errors[alias] = str(exc)
    priced = [alias for alias in plan.candidates if alias not in pricing_errors]
    if not priced:
        return _finish_chat_response(
            _error_response(
                503,
                pricing_errors[plan.candidates[0]],
                dict(response.headers),
            ),
            response,
            auth,
            req.model,
            cost=None,
        )
    if len(priced) != len(plan.candidates):
        logger.warning(
            "Skipping unpriced aliases %s; add rates to config/pricing.yaml. "
            "request_id=%s",
            sorted(pricing_errors),
            st.request_id,
        )
        plan = replace(plan, candidates=priced)

    cache = request.app.state.cache
    info = build_cache_info(
        payload,
        auth.team_id,
        enabled=settings.cache_enabled,
        max_temperature=settings.cache_max_temperature,
        pii_found=st.pii_found,
        injection_flagged=st.injection_flag,
        cache_control=request.headers.get("cache-control"),
        semantic_enabled=settings.semantic_enabled and cache.semantic is not None,
        sem_min=settings.semantic_min_chars,
        sem_max=settings.semantic_max_chars,
    )
    lookup = await cache.lookup(info)
    if req.stream:
        response.headers["X-Cache"] = "BYPASS"
        response.headers["X-Cache-Bypass"] = "stream"
        return await stream_response(
            request,
            auth,
            payload,
            plan,
            time.monotonic() + settings.request_deadline_s,
            month,
        )
    if lookup.kind is not None and lookup.entry is not None:
        body = materialise(lookup.entry)
        saved = float(lookup.entry["cost_usd"])
        st.cache_status = f"{lookup.kind}_hit"
        st.saved_usd = saved
        st.model_used, st.provider = lookup.entry["model_alias"], "cache"
        st.provider_ms, st.attempts = 0, 0
        st.route_tier, st.route_score = plan.tier, plan.score
        st.variant = None  # no model ran: hits must not count in the A/B comparison
        headers = dict(response.headers)
        headers.update(
            {
                "X-Cache": "HIT",
                "X-Cache-Type": lookup.kind,
                "X-Cache-Age": str(lookup.age_s or 0),
                "X-Cost": "0",
                "X-Saved-Cost": f"{saved:.6f}",
            }
        )
        if lookup.score is not None:
            headers["X-Cache-Score"] = f"{lookup.score:.4f}"
        print(
            f"req={st.request_id} cache={lookup.kind} "
            f"latency_ms={(time.perf_counter() - t0) * 1000:.0f}"
        )
        cached_usage = body.get("usage")
        return _finish_chat_response(
            JSONResponse(body, headers=headers),
            response,
            auth,
            req.model,
            cached_usage.get("prompt_tokens") if isinstance(cached_usage, dict) else None,
            cached_usage.get("completion_tokens") if isinstance(cached_usage, dict) else None,
            Decimal(0),
            cache_status=st.cache_status,
            saved_usd=saved,
        )

    st.cache_status = "miss"
    st.saved_usd = 0.0
    response.headers["X-Cache"] = "BYPASS" if info.bypass_reason else "MISS"
    if info.bypass_reason:
        response.headers["X-Cache-Bypass"] = info.bypass_reason

    async def attempt(candidate: str, timeout: float) -> dict[str, Any]:
        # One span per provider attempt, so the trace waterfall shows fallbacks.
        # Exceptions are recorded on the span and marked as errors.
        with stage(
            "provider.attempt",
            alias=candidate,
            provider=router.alias_provider[candidate],
        ):
            return await router.chat(candidate, payload, timeout)

    try:
        alias, result, attempts = await router.executor.run(
            plan.candidates,
            attempt,
            time.monotonic() + settings.request_deadline_s,
            hedge=(
                not req.stream
                and request.headers.get("x-latency-critical", "").strip().lower()
                == "true"
            ),
        )
    except ProviderError as exc:
        return _finish_chat_response(
            openai_error(
                exc.status_code,
                exc.message,
                "invalid_request_error",
                "provider_rejected_request",
                headers=dict(response.headers),
            ),
            response,
            auth,
            req.model,
            cost=None,
        )
    except AllProvidersFailed as exc:
        note_attempts(st, exc.attempts)
        failure_response = all_failed_response(exc)
        failure_response.headers.update(response.headers)
        return _finish_chat_response(
            failure_response,
            response,
            auth,
            req.model,
            cost=None,
        )

    note_attempts(st, attempts)
    prompt_tokens, completion_tokens, estimated = extract_usage(result, payload)
    try:
        cost = cost_usd(alias, prompt_tokens, completion_tokens)
    except ValueError as exc:
        return _finish_chat_response(
            _error_response(503, str(exc), dict(response.headers)),
            response,
            auth,
            req.model,
            cost=None,
        )
    st.prompt_tokens, st.completion_tokens = prompt_tokens, completion_tokens
    st.cost_usd, st.usage_estimated = cost, estimated

    await record_spend(
        request.app.state.redis,
        request.app.state.db,
        auth,
        month,
        cost,
    )

    provider = router.alias_provider[alias]
    st.model_used = alias
    st.provider = provider
    st.route_tier = plan.tier
    st.route_score = plan.score
    st.route_reasons = plan.reasons

    # Output guardrail. Spend was already recorded: the provider is paid regardless.
    findings: dict[str, int] = {}
    if auth.output_action != "off":
        with stage("guardrails.output", action=auth.output_action):
            result, taken, findings = await asyncio.to_thread(
                apply_output_policy,
                result,
                auth.output_action,
                request.app.state.analyzer,
                request.app.state.output_rules,
                settings,
            )
        st.output_action = taken  # none | flagged | redacted | replaced
        if taken != "none":
            response.headers["X-Output-Guardrail"] = taken
            await audit(
                None,
                f"team:{auth.team_id}",
                "output_guardrail",
                {"action": taken, "findings": findings, "request_id": st.request_id},
            )

    # Only clean responses are cached; cache hits are not re-scanned.
    if not findings:
        background_tasks.add_task(
            cache.store,
            info,
            lookup.vector,
            result,
            float(cost),
            alias,
            provider,
        )
    headers = dict(response.headers)
    headers.update(
        {
            "X-Model": alias,
            "X-Provider": provider,
            "X-Route-Tier": plan.tier,
            "X-Fallback-Chain": st.fallback_chain,
            "X-Attempts": str(st.attempts),
            "X-Cost": f"{cost:.6f}",
            "X-Usage-Estimated": str(estimated).lower(),
        }
    )
    if plan.score is not None:
        headers["X-Route-Score"] = str(plan.score)
    return _finish_chat_response(
        JSONResponse(result, headers=headers),
        response,
        auth,
        alias,
        prompt_tokens,
        completion_tokens,
        cost,
        cache_status=st.cache_status,
        saved_usd=st.saved_usd,
    )


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


READY_PROBE_TIMEOUT_S = 5.0


async def _probe(coro) -> str:
    # bounded(), not wait_for: on a frozen database cancelling the query hangs too,
    # and a readiness check must answer on time.
    try:
        await db.bounded(coro, READY_PROBE_TIMEOUT_S)
        return "ok"
    except Exception:
        return "down"


@app.get("/ready")  # deep check; /health stays shallow (no Redis/DB calls)
async def ready(request: Request) -> JSONResponse:
    st = request.app.state
    pg, rd = await asyncio.gather(
        _probe(st.db.fetchval("SELECT 1")), _probe(st.redis.ping())
    )
    semantic = st.cache.semantic if st.cache is not None else None
    qd = await _probe(semantic.client.get_collections()) if semantic else "disabled"
    body = {
        "postgres": pg,
        "redis": rd,
        "qdrant": qd,
        "usage_writer_healthy": st.usage.healthy,
    }
    return JSONResponse(body, status_code=200 if pg == rd == "ok" else 503)


@app.get("/v1/models")
async def list_models(
    request: Request,
    auth: AuthContext = Depends(authenticate),
) -> dict[str, Any]:
    _ = auth
    gateway_router: Router = request.app.state.router
    model_ids = list(
        dict.fromkeys(
            ["auto", *gateway_router.tiers, *gateway_router.models]
        )
    )
    return {
        "object": "list",
        "data": [
            {
                "id": model_id,
                "object": "model",
                "created": 0,
                "owned_by": "gateway",
            }
            for model_id in model_ids
        ],
    }


@app.exception_handler(OpenAIAPIError)
async def handle_openai_error(
    _request: Request,
    exc: OpenAIAPIError,
) -> JSONResponse:
    _ = _request
    return openai_error(exc.status_code, exc.message, exc.type, exc.code, exc.headers)