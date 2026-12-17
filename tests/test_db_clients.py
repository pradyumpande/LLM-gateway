import pytest
import asyncio
from unittest.mock import AsyncMock, Mock

import asyncpg

from app import db, redis_client


def test_create_pool_uses_configured_pool_size(monkeypatch):
    pool = object()
    create_pool = AsyncMock(return_value=pool)
    monkeypatch.setattr(asyncpg, "create_pool", create_pool)

    result = asyncio.run(db.create_pool("postgresql://example", max_size=10))

    assert result is pool
    create_pool.assert_awaited_once_with(
        "postgresql://example",
        min_size=1,
        max_size=10,
        timeout=10,
        command_timeout=20,
        max_inactive_connection_lifetime=240,
        statement_cache_size=100,
    )


def test_create_pool_disables_statement_cache_behind_a_pooler(monkeypatch):
    create_pool = AsyncMock(return_value=object())
    monkeypatch.setattr(asyncpg, "create_pool", create_pool)

    asyncio.run(db.create_pool("postgresql://example", max_size=3, pooler=True))

    assert create_pool.await_args.kwargs["max_size"] == 3
    assert create_pool.await_args.kwargs["statement_cache_size"] == 0


def test_create_redis_client_decodes_responses(monkeypatch):
    client = object()
    from_url = Mock(return_value=client)
    monkeypatch.setattr(redis_client.redis, "from_url", from_url)

    result = redis_client.create_client("redis://example")

    assert result is client
    from_url.assert_called_once_with(
        "redis://example",
        decode_responses=True,
        socket_timeout=2,
        socket_connect_timeout=2,
        health_check_interval=30,
    )


@pytest.mark.parametrize(
    ("dsn", "expected"),
    [
        ("postgresql://u:p@h/db?sslmode=require&channel_binding=require", "postgresql://u:p@h/db?sslmode=require"),
        ("postgresql://u:p@h/db?channel_binding=require&sslmode=require", "postgresql://u:p@h/db?sslmode=require"),
        ("postgresql://u:p@h/db?channel_binding=require", "postgresql://u:p@h/db"),
        ("postgresql://u:p@h/db", "postgresql://u:p@h/db"),
    ],
)
def test_clean_dsn_drops_channel_binding_only(dsn, expected):
    # Neon's copied URL carries channel_binding=require, which asyncpg rejects.
    assert db.clean_dsn(dsn) == expected
