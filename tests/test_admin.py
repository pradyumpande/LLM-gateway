from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

import app.admin.routes as admin_routes
import app.main as main
from app.auth import hash_key
from app.config import ModelConfig, ModelsConfig, ProviderConfig, RoutingConfig


ADMIN_TOKEN = "test-admin-token"
HEADERS = {"X-Admin-Token": ADMIN_TOKEN}


@pytest.fixture
def admin_client(monkeypatch):
    database = SimpleNamespace(
        fetchrow=AsyncMock(),
        fetch=AsyncMock(),
        close=AsyncMock(),
    )
    redis = SimpleNamespace(
        ping=AsyncMock(),
        delete=AsyncMock(),
        aclose=AsyncMock(),
    )
    monkeypatch.setenv("TEST_PROVIDER_KEY", "test-provider-key")
    monkeypatch.setattr(
        main,
        "Settings",
        lambda: SimpleNamespace(
            database_url="postgresql://test",
            log_pool_max=1,
            db_pool_max=2,
            db_pooler=False,
            pii_mode="presidio",
            embed_backend="fastembed",
            gemini_embed_model="gemini-embedding-001",
            gemini_embed_dim=768,
            cache_redis_urls="",
            docs_enabled=True,
            usage_queue_max=100,
            usage_batch_size=10,
            usage_flush_interval_s=0.1,
            audit_queue_max=100,
            output_rules_path="config/output_rules.yaml",
            output_scan_max_chars=200_000,
            output_replacement_text="withheld",
            redis_url="redis://test",
            models_config_path="config/models.yaml",
            request_deadline_s=45,
            provider_call_timeout_s=30,
            stream_first_chunk_timeout_s=15,
            hedge_default_delay_s=1.5,
            max_attempts_per_candidate=2,
            retry_backoff_base_s=0.25,
            retry_backoff_cap_s=2,
            breaker_failure_threshold=5,
            breaker_cooldown_s=30,
            breaker_max_cooldown_s=300,
            penalty_default_s=10,
            penalty_max_s=60,
            penalty_model_not_found_s=300,
            qdrant_url="http://qdrant.test",
            qdrant_api_key=None,
            pii_score_threshold=0.5,
            max_input_chars=200_000,
            injection_flag_threshold=0.4,
            injection_block_threshold=0.8,
            cache_enabled=True,
            cache_ttl_seconds=3600,
            cache_max_temperature=0.7,
            cache_max_bytes=102_400,
            cache_lookup_timeout_s=1.5,
            cache_cleanup_interval_s=600,
            semantic_enabled=False,
            semantic_threshold=0.92,
            semantic_min_chars=8,
            semantic_max_chars=1000,
            embed_model="BAAI/bge-small-en-v1.5",
            fastembed_cache_dir=".cache/fastembed",
            pii_entities=[
                "EMAIL_ADDRESS",
                "IN_PHONE",
                "AADHAAR",
                "IN_PAN",
                "CREDIT_CARD",
            ],
        ),
    )
    monkeypatch.setattr(
        main,
        "load_models_config",
        lambda _path: ModelsConfig(
            providers={
                "test-provider": ProviderConfig(
                    base_url="https://provider.test/v1",
                    api_key_env="TEST_PROVIDER_KEY",
                )
            },
            models={
                "mock-fast": ModelConfig(
                    provider="test-provider",
                    model_id="mock-1",
                )
            },
            routing=RoutingConfig(
                strong_threshold=3,
                tiers={"cheap": ["mock-fast"], "strong": ["mock-fast"]},
            ),
        ),
    )
    monkeypatch.setattr(main, "validate_config", lambda config, _env: config)
    monkeypatch.setattr(
        main,
        "FastEmbedEmbedder",
        lambda model_name, cache_dir: SimpleNamespace(dim=384, name=model_name),
    )
    monkeypatch.setattr(
        main,
        "build_analyzer",
        Mock(return_value=SimpleNamespace(analyze=Mock(return_value=[]))),
    )
    monkeypatch.setattr(main.db, "create_pool", AsyncMock(return_value=database))
    monkeypatch.setattr(
        main.redis_client,
        "create_client",
        Mock(return_value=redis),
    )
    monkeypatch.setattr(
        admin_routes,
        "Settings",
        lambda: SimpleNamespace(admin_token=ADMIN_TOKEN),
    )

    monkeypatch.setattr(admin_routes, "audit_now", AsyncMock())
    with TestClient(main.app) as client:
        database.fetch.reset_mock()  # ignore the startup spend reseed
        yield client, database, redis


def test_admin_routes_reject_missing_and_invalid_tokens(admin_client):
    client, database, _ = admin_client

    assert client.get("/admin/teams").status_code == 401
    assert client.get(
        "/admin/teams",
        headers={"X-Admin-Token": "wrong-token"},
    ).status_code == 401
    assert client.delete("/admin/cache").status_code == 401
    database.fetch.assert_not_awaited()


def test_logging_stats_reports_writer_counters(admin_client):
    client, _, _ = admin_client

    assert client.get("/admin/logging").status_code == 401
    response = client.get("/admin/logging", headers=HEADERS)

    assert response.status_code == 200
    body = response.json()
    assert body["audit"]["healthy"] is True
    assert body["usage"] == {
        "queue_depth": 0,
        "in_flight": 0,
        "written": 0,
        "dropped": 0,
        "failed_batches": 0,
        "poisoned": 0,
        "lost": 0,
        "healthy": True,
        "suppressed_anonymous": 0,
    }


def test_spend_reseed_endpoint_returns_seeded_count(admin_client, monkeypatch):
    client, database, redis = admin_client
    reseed = AsyncMock(return_value=2)
    monkeypatch.setattr(admin_routes, "reseed_spend", reseed)

    assert client.post("/admin/spend/reseed").status_code == 401
    response = client.post("/admin/spend/reseed", headers=HEADERS)

    assert response.status_code == 200
    assert response.json() == {"seeded": 2}
    reseed.assert_awaited_once_with(database, redis)


def test_route_preview_returns_decision_for_admin_request(admin_client):
    client, _, _ = admin_client

    response = client.post(
        "/admin/route-preview",
        headers=HEADERS,
        json={
            "messages": [
                {
                    "role": "user",
                    "content": (
                        "Explain step by step why quicksort is O(n log n) "
                        "on average and prove it"
                    ),
                }
            ]
        },
    )

    assert response.status_code == 200
    assert response.json() == {
        "tier": "strong",
        "score": 3,
        "reasons": ["reasoning(prove,step-by-step)+2", "math+1"],
    }


def test_provider_status_and_reset_are_admin_protected(admin_client):
    client, _, _ = admin_client
    gateway_router = main.app.state.router
    breaker = gateway_router.breakers.get("test-provider")
    for _ in range(breaker.failure_threshold):
        breaker.record_failure()
    gateway_router.executor.penalty["mock-fast"] = (
        gateway_router.executor.clock() + 10
    )

    status = client.get("/admin/providers", headers=HEADERS)

    assert status.status_code == 200
    assert status.json()["breakers"]["test-provider"]["state"] == "open"
    assert status.json()["penalties"]["mock-fast"] > 0

    reset = client.post(
        "/admin/providers/test-provider/reset",
        headers=HEADERS,
    )

    assert reset.status_code == 200
    assert reset.json() == {"ok": True}
    assert breaker.snapshot()["state"] == "closed"
    assert "mock-fast" not in gateway_router.executor.penalty
    assert (
        client.post("/admin/providers/missing/reset", headers=HEADERS).status_code
        == 404
    )


def test_non_ascii_invalid_admin_token_is_rejected(monkeypatch):
    monkeypatch.setattr(
        admin_routes,
        "Settings",
        lambda: SimpleNamespace(admin_token=ADMIN_TOKEN),
    )

    with pytest.raises(HTTPException) as exc_info:
        admin_routes.require_admin_token("tést-token")

    assert exc_info.value.status_code == 401


def test_create_team_uses_parameterized_insert(admin_client):
    client, database, _ = admin_client
    database.fetchrow.return_value = {
        "id": 7,
        "name": "search-team",
        "monthly_budget_usd": Decimal("5"),
        "rate_limit_rpm": 60,
        "burst": 10,
        "pii_action": "mask",
        "created_at": datetime(2026, 1, 1, tzinfo=timezone.utc),
    }

    response = client.post(
        "/admin/teams",
        headers=HEADERS,
        json={
            "name": "search-team",
            "monthly_budget_usd": 5,
            "rate_limit_rpm": 60,
            "burst": 10,
        },
    )

    assert response.status_code == 200
    assert response.json()["name"] == "search-team"
    query, *values = database.fetchrow.await_args.args
    assert "VALUES ($1, $2, $3, $4, $5, $6)" in query
    assert "search-team" not in query
    assert values == ["search-team", Decimal("5"), 60, 10, "mask", "flag"]


def test_create_team_duplicate_name_returns_409(admin_client):
    import asyncpg

    client, database, _ = admin_client
    database.fetchrow.side_effect = asyncpg.UniqueViolationError("duplicate")

    response = client.post(
        "/admin/teams",
        headers=HEADERS,
        json={
            "name": "search-team",
            "monthly_budget_usd": 5,
            "rate_limit_rpm": 60,
            "burst": 10,
        },
    )

    assert response.status_code == 409
    assert "already exists" in response.json()["detail"]


def test_create_team_rejects_non_positive_limits(admin_client):
    client, database, _ = admin_client

    response = client.post(
        "/admin/teams",
        headers=HEADERS,
        json={
            "name": "bad-team",
            "monthly_budget_usd": 5,
            "rate_limit_rpm": 0,
            "burst": 10,
        },
    )

    assert response.status_code == 422
    database.fetchrow.assert_not_awaited()


def test_patch_team_and_list_teams(admin_client):
    client, database, redis = admin_client
    team = {
        "id": 7,
        "name": "search-team",
        "monthly_budget_usd": Decimal("8"),
        "rate_limit_rpm": 90,
        "burst": 12,
        "pii_action": "log_only",
        "created_at": datetime(2026, 1, 1, tzinfo=timezone.utc),
    }
    database.fetchrow.return_value = team
    database.fetch.side_effect = [
        [{"key_hash": "cached-hash-one"}, {"key_hash": "cached-hash-two"}],
        [team],
    ]
    update = client.patch(
        "/admin/teams/7",
        headers=HEADERS,
        json={
            "monthly_budget_usd": 8,
            "rate_limit_rpm": 90,
            "burst": 12,
            "pii_action": "log_only",
        },
    )

    assert update.status_code == 200
    assert update.json()["pii_action"] == "log_only"
    query, *values = database.fetchrow.await_args.args
    assert "WHERE id = $1" in query
    assert "search-team" not in query
    assert "pii_action = COALESCE($5, pii_action)" in query
    assert values == [7, Decimal("8"), 90, 12, "log_only", None]
    redis.delete.assert_awaited_once_with(
        "auth:cached-hash-one",
        "auth:cached-hash-two",
    )

    listing = client.get("/admin/teams", headers=HEADERS)

    assert listing.status_code == 200
    assert listing.json()[0]["id"] == 7
    assert database.fetch.await_count == 2


def test_patch_team_rejects_unknown_pii_action(admin_client):
    client, database, _ = admin_client

    response = client.patch(
        "/admin/teams/7",
        headers=HEADERS,
        json={"pii_action": "allow_all"},
    )

    assert response.status_code == 422
    database.fetchrow.assert_not_awaited()


def test_create_team_key_returns_secret_once_and_stores_only_hash(admin_client, monkeypatch):
    client, database, _ = admin_client
    key = "gw_once-only-secret"
    monkeypatch.setattr(admin_routes, "generate_key", lambda: key)
    database.fetchrow.return_value = {
        "id": 3,
        "team_id": 7,
        "key_prefix": key[:8],
        "active": True,
    }

    response = client.post("/admin/teams/7/keys", headers=HEADERS)

    assert response.status_code == 200
    assert response.json()["key"] == key
    assert "key_hash" not in response.json()
    query, *values = database.fetchrow.await_args.args
    assert "$1" in query and "$2" in query and "$3" in query
    assert key not in query
    assert values == [7, key[:8], hash_key(key)]


def test_delete_key_deactivates_and_invalidates_redis_cache(admin_client):
    client, database, redis = admin_client
    database.fetchrow.return_value = {
        "id": 3,
        "team_id": 7,
        "key_prefix": "gw_abc",
        "key_hash": "hashed-key",
    }

    response = client.delete("/admin/keys/3", headers=HEADERS)

    assert response.status_code == 200
    assert response.json() == {"id": 3, "active": False}
    query, *values = database.fetchrow.await_args.args
    assert "SET active = FALSE" in query
    assert "WHERE id = $1" in query
    assert values == [3]
    redis.delete.assert_awaited_once_with("auth:hashed-key")
    admin_routes.audit_now.assert_awaited_once_with(
        "admin", "key_revoked", {"key_id": 3, "team_id": 7, "prefix": "gw_abc"}
    )


def test_purge_cache_requires_scope_and_deletes_team_entries(admin_client):
    client, _, redis = admin_client
    missing_scope = client.delete("/admin/cache", headers=HEADERS)

    assert missing_scope.status_code == 400
    redis.delete.assert_not_awaited()

    scanned = {}

    async def scan_iter(*, match, count):
        scanned.update(match=match, count=count)
        for key in ("cache:exact:7:first", "cache:exact:7:second"):
            yield key

    redis.scan_iter = scan_iter
    redis.delete = AsyncMock(side_effect=[1, 1])
    semantic = SimpleNamespace(
        count_team=AsyncMock(return_value=3),
        purge_team=AsyncMock(),
        purge_all=AsyncMock(),
    )
    main.app.state.cache = SimpleNamespace(semantic=semantic)

    response = client.delete("/admin/cache?team_id=7", headers=HEADERS)

    assert response.status_code == 200
    assert response.json() == {"exact_deleted": 2, "semantic_deleted": 3}
    assert scanned == {"match": "cache:exact:7:*", "count": 500}
    assert redis.delete.await_args_list == [
        call("cache:exact:7:first"),
        call("cache:exact:7:second"),
    ]
    semantic.count_team.assert_awaited_once_with(7)
    semantic.purge_team.assert_awaited_once_with(7)
    semantic.purge_all.assert_not_awaited()


def test_purge_cache_everything_uses_global_redis_and_semantic_purge(admin_client):
    client, _, redis = admin_client
    scanned = {}

    async def scan_iter(*, match, count):
        scanned.update(match=match, count=count)
        yield "cache:exact:7:first"

    redis.scan_iter = scan_iter
    redis.delete = AsyncMock(return_value=1)
    semantic = SimpleNamespace(
        count_team=AsyncMock(),
        purge_team=AsyncMock(),
        purge_all=AsyncMock(),
    )
    main.app.state.cache = SimpleNamespace(semantic=semantic)

    response = client.delete("/admin/cache?everything=true", headers=HEADERS)

    assert response.status_code == 200
    assert response.json() == {"exact_deleted": 1, "semantic_deleted": "all"}
    assert scanned == {"match": "cache:exact:*", "count": 500}
    semantic.purge_all.assert_awaited_once()
    semantic.count_team.assert_not_awaited()
    semantic.purge_team.assert_not_awaited()
