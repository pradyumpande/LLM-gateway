import asyncio
import json
import logging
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
from app.router.errors import AllProvidersFailed, chain_string
from app.router.helpers import all_failed_response
from app.router.classifier import message_text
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
    headers = {
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",
        "X-Cache": "BYPASS",
        "X-Cache-Bypass": "stream",
        "X-RateLimit-Limit": str(ctx.rpm),
        "X-Team": ctx.team_name,
        "X-Cost": "unknown",
    }

    try:
        alias, handle, attempts = await router.executor.run(
            plan.candidates,
            lambda candidate, timeout: router.open_stream(
                candidate,
                payload,
                timeout,
            ),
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
        response = all_failed_response(error)
        response.headers.update(headers)
        return response

    provider = router.alias_provider[alias]
    request.state.model_used = alias
    request.state.provider = provider
    request.state.fallback_chain = chain_string(attempts)
    request.state.route_tier = plan.tier
    request.state.route_score = plan.score
    request.state.route_reasons = plan.reasons
    request.state.cache_status = "bypass"
    request.state.saved_usd = 0.0
    headers.update(
        {
            "X-Model": alias,
            "X-Provider": provider,
            "X-Route-Tier": plan.tier,
            "X-Fallback-Chain": chain_string(attempts),
            "X-Attempts": str(
                sum(attempt.outcome != "skipped" for attempt in attempts)
            ),
        }
    )
    if plan.score is not None:
        headers["X-Route-Score"] = str(plan.score)

    return StreamingResponse(
        sse_body(request.app, handle, alias, provider, payload, ctx, month),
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
        yield (
            'data: {"error": {"message": "upstream stream interrupted", '
            '"type": "provider_error", "code": 502}}\n\n'
        )
        yield "data: [DONE]\n\n"
    finally:
        task = asyncio.create_task(
            finalize_stream(
                app,
                handle,
                alias,
                payload,
                ctx,
                month,
                usage,
                output_chars,
            )
        )
        app.state.bg_tasks.add(task)
        task.add_done_callback(app.state.bg_tasks.discard)


async def finalize_stream(
    app: Any,
    handle: StreamHandle,
    alias: str,
    payload: dict[str, Any],
    ctx: AuthContext,
    month: str,
    usage: dict[str, Any] | None,
    output_chars: int,
) -> None:
    try:
        await handle.resp.aclose()
        prompt_tokens = usage.get("prompt_tokens") if usage else None
        completion_tokens = usage.get("completion_tokens") if usage else None
        if (
            isinstance(prompt_tokens, int)
            and not isinstance(prompt_tokens, bool)
            and prompt_tokens >= 0
            and isinstance(completion_tokens, int)
            and not isinstance(completion_tokens, bool)
            and completion_tokens >= 0
        ):
            estimated = False
        else:
            prompt_tokens = sum(
                len(message_text(message))
                for message in payload["messages"]
                if isinstance(message, dict)
            ) // 4
            completion_tokens = output_chars // 4
            estimated = True
        cost = cost_usd(alias, prompt_tokens, completion_tokens)
        await record_spend(
            app.state.redis,
            app.state.db,
            ctx,
            month,
            cost,
        )
        log.info(
            "stream finalized alias=%s tokens=%s+%s cost=%s estimated=%s",
            alias,
            prompt_tokens,
            completion_tokens,
            f"{cost:.6f}",
            estimated,
        )
    except Exception:
        log.exception("stream finalize failed alias=%s", alias)
