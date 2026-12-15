import asyncio
import json
import logging
from decimal import Decimal
from typing import Any, AsyncIterator

import httpx
from fastapi import Request
from fastapi.responses import JSONResponse, StreamingResponse

from app.auth import AuthContext
from app.budget import record_spend
from app.errors import openai_error
from app.providers.base import ProviderError
from app.providers.openai_compat import StreamHandle
from app.router import RoutePlan, Router
from app.router.errors import AllProvidersFailed
from app.router.helpers import all_failed_response, note_attempts
from app.router.classifier import message_text
from app.telemetry import stage
from app.usage.pricing import cost_usd


log = logging.getLogger("gateway.streaming")


async def stream_response(
    request: Request,
    ctx: AuthContext,
    payload: dict[str, Any],
    plan: RoutePlan,
    deadline: float,
    month: str,
) -> StreamingResponse | JSONResponse:
    router: Router = request.app.state.router
    st = request.state
    st.cache_status = "miss"  # streams always bypass the cache
    st.route_tier, st.route_score = plan.tier, plan.score
    headers = {
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",
        "X-Cache": "BYPASS",
        "X-Cache-Bypass": "stream",
        "X-RateLimit-Limit": str(ctx.rpm),
        "X-Team": ctx.team_name,
        "X-Cost": "unknown",
    }

    async def attempt(candidate: str, timeout: float) -> StreamHandle:
        # Covers opening the stream (headers + first chunk), not the whole body.
        with stage(
            "provider.attempt",
            alias=candidate,
            provider=router.alias_provider[candidate],
            stream=True,
        ):
            return await router.open_stream(candidate, payload, timeout)

    try:
        alias, handle, attempts = await router.executor.run(
            plan.candidates,
            attempt,
            deadline,
        )
    except ProviderError as error:
        return openai_error(
            error.status_code,
            error.message,
            "invalid_request_error",
            "provider_rejected_request",
            headers=headers,
        )
    except AllProvidersFailed as error:
        note_attempts(st, error.attempts, stream=True)
        response = all_failed_response(error)
        response.headers.update(headers)
        return response

    provider = router.alias_provider[alias]
    note_attempts(st, attempts, stream=True)
    st.model_used, st.provider = alias, provider
    st.route_reasons = plan.reasons
    st.saved_usd = 0.0
    headers.update(
        {
            "X-Model": alias,
            "X-Provider": provider,
            "X-Route-Tier": plan.tier,
            "X-Fallback-Chain": st.fallback_chain,
            "X-Attempts": str(st.attempts),
        }
    )
    if plan.score is not None:
        headers["X-Route-Score"] = str(plan.score)

    return StreamingResponse(
        sse_body(request.app, handle, alias, provider, payload, ctx, month, st),
        media_type="text/event-stream",
        headers=headers,
    )


async def sse_body(
    app: Any,
    handle: StreamHandle,
    alias: str,
    provider: str,
    payload: dict[str, Any],
    ctx: AuthContext,
    month: str,
    st: Any,
) -> AsyncIterator[str]:
    breaker = app.state.router.breakers.get(provider)
    usage: dict[str, Any] | None = None
    output_chars = 0

    def consume(line: str) -> None:
        nonlocal usage, output_chars
        if not line.startswith("data:"):
            return
        data = line[5:].strip()
        if not data or data == "[DONE]":
            return
        try:
            event = json.loads(data)
        except ValueError:
            return
        if not isinstance(event, dict):
            return
        if isinstance(event.get("usage"), dict):
            usage = event["usage"]
        choices = event.get("choices")
        if not isinstance(choices, list):
            return
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            delta = choice.get("delta")
            if isinstance(delta, dict):
                piece = delta.get("content")
                if isinstance(piece, str):
                    output_chars += len(piece)

    try:
        for line in handle.prefix:
            consume(line)
            yield line + "\n"
        async for line in handle.lines:
            consume(line)
            yield line + "\n"
    except (httpx.HTTPError, asyncio.TimeoutError, RuntimeError):
        breaker.record_failure()
        st.error_code = "stream_interrupted"
        yield (
            'data: {"error": {"message": "upstream stream interrupted", '
            '"type": "provider_error", "code": 502}}\n\n'
        )
        yield "data: [DONE]\n\n"
    finally:
        # No awaits here: this also runs when the client disconnects. Tokens and
        # cost are set synchronously so the middleware's usage row has them;
        # only closing the upstream and recording spend go to a task.
        cost = _settle_usage(st, alias, payload, usage, output_chars)
        task = asyncio.create_task(finalize_stream(app, handle, alias, ctx, month, cost))
        app.state.bg_tasks.add(task)
        task.add_done_callback(app.state.bg_tasks.discard)


def _settle_usage(
    st: Any,
    alias: str,
    payload: dict[str, Any],
    usage: dict[str, Any] | None,
    output_chars: int,
) -> Decimal | None:
    prompt_tokens = usage.get("prompt_tokens") if usage else None
    completion_tokens = usage.get("completion_tokens") if usage else None
    if _is_count(prompt_tokens) and _is_count(completion_tokens):
        estimated = False
    else:
        prompt_tokens = sum(
            len(message_text(message))
            for message in payload["messages"]
            if isinstance(message, dict)
        ) // 4
        completion_tokens = output_chars // 4
        estimated = True
    st.prompt_tokens, st.completion_tokens = prompt_tokens, completion_tokens
    st.usage_estimated = estimated
    try:
        cost = cost_usd(alias, prompt_tokens, completion_tokens)
    except Exception:
        log.exception("stream cost failed alias=%s", alias)
        return None
    st.cost_usd = cost
    return cost


def _is_count(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


async def finalize_stream(
    app: Any,
    handle: StreamHandle,
    alias: str,
    ctx: AuthContext,
    month: str,
    cost: Decimal | None,
) -> None:
    try:
        await handle.resp.aclose()  # stops the provider generating tokens
        if cost is not None:
            # Partial streams are billed for what was sent.
            await record_spend(app.state.redis, app.state.db, ctx, month, cost)
        log.info("stream finalized alias=%s cost=%s", alias, cost)
    except Exception:
        log.exception("stream finalize failed alias=%s", alias)
