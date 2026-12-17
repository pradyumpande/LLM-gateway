"""One ASGI middleware that turns every /v1 request into a usage_logs row.

Handlers only *annotate* request.state (team, model, tokens, cost, ...).
This middleware reads those annotations after the response has been sent,
so every exit path (401, 429, guardrail block, 404, success, all providers
failed, crash) is logged by one piece of code.

Only metadata is logged: IDs, aliases, counts, flags, statuses. Never prompt
or response text.
"""

import logging
import re
import socket
import time
import uuid
from datetime import datetime, timezone
from decimal import Decimal

from opentelemetry import trace
from starlette.datastructures import MutableHeaders

from app.usage.logger import UsageRecord

# Which replica answered: lets load tests see nginx spreading requests.
POD = socket.gethostname()

log = logging.getLogger("gateway.obs")

# Accept a caller's X-Request-Id only if it is a sane token; otherwise mint one.
_RID_OK = re.compile(r"^[A-Za-z0-9._\-]{8,64}$")


def _cut(value, n):
    return value[:n] if isinstance(value, str) else value


def _dec(value) -> Decimal:
    return Decimal(f"{float(value or 0):.6f}")


class ObservabilityMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        state = scope.setdefault("state", {})  # the same dict request.state reads/writes
        incoming = next(
            (v.decode("latin-1") for k, v in scope["headers"] if k == b"x-request-id"),
            None,
        )
        rid = incoming if incoming and _RID_OK.match(incoming) else uuid.uuid4().hex
        state["request_id"] = rid
        ts, t_start = datetime.now(timezone.utc), time.perf_counter()
        span = trace.get_current_span()  # the server span, once tracing is on
        ctx = span.get_span_context()
        trace_id = format(ctx.trace_id, "032x") if ctx.is_valid else None
        seen = {"status": None, "error_code": None, "t_end": None}

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                seen["status"] = message["status"]
                headers = MutableHeaders(scope=message)
                headers["X-Request-Id"] = rid
                headers["X-Pod"] = POD
                if trace_id:
                    headers["X-Trace-Id"] = trace_id
                if state.get("pii_masked_count"):
                    headers["X-PII-Masked"] = str(state["pii_masked_count"])
                if state.get("injection_flag"):
                    headers["X-Injection-Flag"] = "true"
                seen["error_code"] = headers.get("x-gateway-error")
            elif message["type"] == "http.response.body" and not message.get("more_body", False):
                # Last byte. BackgroundTasks (cache store) run AFTER this, so they
                # must not count towards latency.
                seen["t_end"] = time.perf_counter()
                # The OTel server span ends when this message is sent, so enrich
                # it now; request.state is complete by this point.
                _annotate_span(span, state, seen["status"], seen["error_code"])
            await send(message)

        crashed = False
        try:
            await self.app(scope, receive, send_wrapper)
        except BaseException:
            crashed = True
            raise
        finally:
            if crashed:  # no response passed through send_wrapper yet
                _annotate_span(span, state, 500, "internal_error")
            if scope["path"].startswith("/v1/"):  # only LLM traffic is "usage"
                try:
                    self._finish(scope, state, ts, t_start, seen, crashed, trace_id)
                except Exception:
                    log.exception("failed to build usage record")

    def _finish(self, scope, state, ts, t_start, seen, crashed, trace_id):
        status = seen["status"] if seen["status"] is not None else (500 if crashed else 499)
        latency_ms = int(((seen["t_end"] or time.perf_counter()) - t_start) * 1000)
        g = state.get
        stream = bool(g("stream", False))
        provider_ms = g("provider_ms")
        error_code = g("error_code") or seen["error_code"]
        if not error_code:
            if crashed:
                error_code = "internal_error"
            elif status == 422:
                error_code = "validation_error"

        rec = UsageRecord(
            ts=ts,
            request_id=state["request_id"],
            team_id=g("team_id"),
            key_id=g("key_id"),
            model_requested=_cut(g("model_requested"), 100),
            model_used=g("model_used"),
            provider=g("provider"),
            cache_status=g("cache_status"),
            status=status,
            prompt_tokens=int(g("prompt_tokens", 0) or 0),
            completion_tokens=int(g("completion_tokens", 0) or 0),
            cost_usd=_dec(g("cost_usd", 0)),
            saved_usd=_dec(g("saved_usd", 0)),
            latency_ms=latency_ms,
            # For streams the provider time *is* the stream, so overhead is meaningless.
            overhead_ms=None if stream else max(0, latency_ms - (provider_ms or 0)),
            provider_ms=provider_ms,
            attempts=int(g("attempts", 0) or 0),
            fallback_chain=_cut(g("fallback_chain"), 500),
            pii_found=bool(g("pii_found", False)),
            injection_flag=bool(g("injection_flag", False)),
            route_tier=g("route_tier"),
            route_score=g("route_score"),
            usage_estimated=bool(g("usage_estimated", False)),
            stream=stream,
            error_code=_cut(error_code, 100),
            output_action=g("output_action"),
            variant=g("variant"),
            prompt_ref=_cut(g("prompt_ref"), 200),
            trace_id=trace_id,
        )
        usage = getattr(scope["app"].state, "usage", None)
        if usage:
            usage.log(rec)


def _annotate_span(span, state: dict, status, header_error_code=None) -> None:
    """Copy request.state onto the trace's root span: IDs and statuses, no content."""
    if not span.is_recording():
        return
    for key, value in (
        ("gw.team_id", state.get("team_id")),
        ("gw.model_used", state.get("model_used")),
        ("gw.provider", state.get("provider")),
        ("gw.cache_status", state.get("cache_status")),
        ("gw.route_tier", state.get("route_tier")),
        ("gw.status", status),
        ("gw.fallback_chain", _cut(state.get("fallback_chain"), 500)),
        ("gw.output_action", state.get("output_action")),
        ("gw.error_code", state.get("error_code") or header_error_code),
    ):
        if value is not None:
            span.set_attribute(key, value)
