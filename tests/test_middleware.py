import asyncio
import uuid
from decimal import Decimal

import pytest
from fastapi import BackgroundTasks, FastAPI, Request
from fastapi.testclient import TestClient
from pydantic import BaseModel

from app.errors import openai_error
from app.middleware import ObservabilityMiddleware


class FakeUsage:
    def __init__(self):
        self.records = []

    def log(self, rec):
        self.records.append(rec)
        return True


class Body(BaseModel):
    model: str


def _app():
    app = FastAPI()
    app.add_middleware(ObservabilityMiddleware)
    app.state.usage = FakeUsage()

    @app.post("/v1/ok")
    async def ok(request: Request, background: BackgroundTasks):
        st = request.state
        st.team_id, st.key_id = 7, 3
        st.model_requested, st.model_used, st.provider = "auto", "cheap-a", "prov"
        st.prompt_tokens, st.completion_tokens = 10, 5
        st.cost_usd = Decimal("0.0012345678")
        st.provider_ms, st.attempts, st.fallback_chain = 20, 1, "cheap-a:200"
        st.pii_masked_count = 2
        background.add_task(asyncio.sleep, 0.3)  # must not count as latency
        return {"ok": True}

    @app.post("/v1/denied")
    async def denied():
        return openai_error(401, "nope", "invalid_request_error", "invalid_api_key")

    @app.post("/v1/validated")
    async def validated(body: Body):
        return body

    @app.post("/v1/stream")
    async def stream(request: Request):
        request.state.stream = True
        request.state.provider_ms = None
        return {"ok": True}

    @app.post("/v1/boom")
    async def boom():
        raise RuntimeError("crash")

    @app.get("/health")
    async def health():
        return {"ok": True}

    return app


def test_success_builds_usage_record_without_background_time():
    app = _app()
    with TestClient(app) as client:
        response = client.post("/v1/ok")

    assert response.status_code == 200
    assert response.headers["X-PII-Masked"] == "2"
    [rec] = app.state.usage.records
    assert rec.request_id == response.headers["X-Request-Id"]
    assert (rec.team_id, rec.key_id, rec.model_used, rec.status) == (7, 3, "cheap-a", 200)
    assert rec.cost_usd == Decimal("0.001235")
    assert rec.latency_ms < 300  # background task excluded
    assert rec.overhead_ms == max(0, rec.latency_ms - 20)
    assert rec.error_code is None and rec.stream is False and rec.trace_id is None


def test_error_code_comes_from_gateway_error_header():
    app = _app()
    with TestClient(app) as client:
        response = client.post("/v1/denied")

    assert response.headers["X-Gateway-Error"] == "invalid_api_key"
    [rec] = app.state.usage.records
    assert (rec.status, rec.team_id, rec.error_code) == (401, None, "invalid_api_key")


def test_validation_error_and_crash_get_error_codes():
    app = _app()
    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.post("/v1/validated", json={}).status_code == 422
        assert client.post("/v1/boom").status_code == 500

    validation, crash = app.state.usage.records
    assert validation.error_code == "validation_error"
    assert (crash.status, crash.error_code) == (500, "internal_error")


def test_stream_has_no_overhead():
    app = _app()
    with TestClient(app) as client:
        client.post("/v1/stream")

    [rec] = app.state.usage.records
    assert rec.stream is True and rec.overhead_ms is None


def test_non_v1_paths_are_not_logged_but_get_request_id():
    app = _app()
    with TestClient(app) as client:
        response = client.get("/health")

    assert uuid.UUID(response.headers["X-Request-Id"])
    assert app.state.usage.records == []


@pytest.mark.parametrize(
    ("sent", "echoed"),
    [("abc", False), ("client-req-0123456789", True), ("bad id with spaces!", False)],
)
def test_incoming_request_id_is_echoed_only_when_valid(sent, echoed):
    app = _app()
    with TestClient(app) as client:
        response = client.get("/health", headers={"X-Request-Id": sent})

    assert (response.headers["X-Request-Id"] == sent) is echoed
