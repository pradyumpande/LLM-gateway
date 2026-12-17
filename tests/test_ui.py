from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import app.main as main
from app import ui
from app.auth import AuthContext, authenticate
from app.config import ModelConfig, ModelsConfig, ProviderConfig, RoutingConfig

ADMIN = "test-admin-token"
SUMMARY = {"requests": 3, "ok": 2, "errors": 1, "cost_usd": Decimal("0.0012")}
RECENT = [{"ts": datetime(2026, 12, 1, tzinfo=timezone.utc), "request_id": "r1", "team_id": 7, "status": 200}]


class FakeDB:
    def __init__(self):
        self.calls = []

    async def fetchrow(self, sql, *args):
        self.calls.append((sql, args))
        return SUMMARY

    async def fetch(self, sql, *args):
        self.calls.append((sql, args))
        if "FROM teams t LEFT JOIN" in sql:
            return [{"id": 7, "name": "search", "monthly_budget_usd": Decimal("50")}]
        if "FROM api_keys" in sql:
            return [{"id": 1, "team_id": 7, "team_name": "search", "key_prefix": "gw_abcde", "active": True}]
        return RECENT


def _app(monkeypatch, spent="12.5"):
    monkeypatch.setenv("ADMIN_TOKEN", ADMIN)
    app = FastAPI()
    app.include_router(ui.router)
    app.include_router(ui.admin_router)
    db = FakeDB()
    cfg = ModelsConfig(
        providers={"p1": ProviderConfig(base_url="http://p1/v1", api_key_env="SECRET_KEY_ENV")},
        models={"m1": ModelConfig(provider="p1", model_id="model-1")},
        routing=RoutingConfig(strong_threshold=2, tiers={"cheap": ["m1"]}),
    )
    app.state.db = db
    app.state.redis = SimpleNamespace(get=AsyncMock(return_value=spent), mget=AsyncMock(return_value=["3.5"]))
    app.state.models_config = cfg
    app.state.router = SimpleNamespace(tiers=cfg.routing.tiers, strong_threshold=2)
    app.state.cache = SimpleNamespace(semantic=None)
    app.state.settings = main.Settings()
    app.dependency_overrides[authenticate] = lambda: AuthContext(
        team_id=7, key_id=3, team_name="search", rpm=60, burst=10,
        budget_usd=Decimal("50"), pii_action="mask", output_action="redact",
    )
    return app, db


def test_root_redirects_to_console(monkeypatch):
    app, _ = _app(monkeypatch)
    response = TestClient(app).get("/", follow_redirects=False)
    assert response.status_code == 307
    assert response.headers["location"] == "/ui/"


def test_me_reports_team_spend_and_only_its_own_usage(monkeypatch):
    app, db = _app(monkeypatch)
    body = TestClient(app).get("/api/me").json()

    assert body["team"]["name"] == "search"
    assert body["team"]["output_action"] == "redact"
    assert body["spend"] == {
        "month": body["month"], "spent_usd": 12.5, "budget_usd": 50.0,
        "remaining_usd": 37.5, "percent": 25.0,
    }
    assert body["summary"]["requests"] == 3
    assert body["recent"][0]["request_id"] == "r1"
    # every usage query is scoped to the caller's team
    assert db.calls and all(args[0] == 7 for _, args in db.calls)


def test_me_without_spend_counter_is_zero(monkeypatch):
    app, _ = _app(monkeypatch, spent=None)
    assert TestClient(app).get("/api/me").json()["spend"]["spent_usd"] == 0.0


def test_me_endpoint_is_not_under_v1():
    # The middleware bills every /v1 request as usage; the console must not.
    paths = {r.path for r in ui.router.routes}
    assert "/api/me" in paths and not any(p.startswith("/v1") for p in paths)


@pytest.mark.parametrize("path", ["/admin/overview", "/admin/keys", "/admin/requests"])
def test_admin_endpoints_need_the_admin_token(monkeypatch, path):
    app, _ = _app(monkeypatch)
    client = TestClient(app)
    assert client.get(path).status_code == 401
    assert client.get(path, headers={"X-Admin-Token": "wrong"}).status_code == 401
    assert client.get(path, headers={"X-Admin-Token": ADMIN}).status_code == 200


def test_admin_overview_has_live_spend_and_config_without_secrets(monkeypatch):
    app, _ = _app(monkeypatch)
    response = TestClient(app).get("/admin/overview", headers={"X-Admin-Token": ADMIN})
    body = response.json()
    assert body["teams"][0]["spent_usd"] == 3.5
    assert body["config"]["models"] == {"m1": {"provider": "p1", "model_id": "model-1"}}
    assert body["config"]["providers"] == {"p1": {"base_url": "http://p1/v1"}}
    assert "SECRET_KEY_ENV" not in response.text


def test_admin_requests_filters_by_team_and_request_id(monkeypatch):
    app, db = _app(monkeypatch)
    TestClient(app).get(
        "/admin/requests?team_id=7&request_id=r1&limit=9999", headers={"X-Admin-Token": ADMIN}
    )
    _, args = db.calls[-1]
    assert args == (7, ui.MAX_ROWS, "r1")


def test_main_app_serves_console_and_status():
    client = TestClient(main.app)  # no lifespan: static files need none
    page = client.get("/ui/")
    assert page.status_code == 200
    assert "LLM Gateway" in page.text
    assert client.get("/ui/app.js").status_code == 200
    assert client.get("/ui/app.css").status_code == 200
