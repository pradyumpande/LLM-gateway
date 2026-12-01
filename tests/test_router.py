import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app.config import ModelConfig, ModelsConfig, ProviderConfig, RoutingConfig
from app.router import ModelNotFound, Router
from app.router.errors import AllProvidersFailed, Attempt
from app.router.helpers import all_failed_response, extract_usage
from app.providers.openai_compat import StreamHandle


def _settings():
    return SimpleNamespace(
        breaker_failure_threshold=5,
        breaker_cooldown_s=30,
        breaker_max_cooldown_s=300,
        provider_call_timeout_s=30,
        stream_first_chunk_timeout_s=15,
        hedge_default_delay_s=1.5,
        max_attempts_per_candidate=2,
        retry_backoff_base_s=0.25,
        retry_backoff_cap_s=2,
        penalty_default_s=10,
        penalty_max_s=60,
        penalty_model_not_found_s=300,
    )


def _config():
    return ModelsConfig(
        providers={
            "mock-a": ProviderConfig(
                base_url="http://localhost:9000/v1",
                api_key_env="KEY_A",
            ),
            "mock-b": ProviderConfig(
                base_url="http://localhost:9001/v1",
                api_key_env="KEY_B",
            ),
        },
        models={
            "cheap-a": ModelConfig(provider="mock-a", model_id="small"),
            "strong-b": ModelConfig(provider="mock-b", model_id="large"),
        },
        routing=RoutingConfig(
            strong_threshold=3,
            tiers={"cheap": ["cheap-a"], "strong": ["strong-b"]},
        ),
    )


def test_router_plans_auto_tiers_and_pinned_models():
    client = httpx.AsyncClient()
    router = Router(
        _config(),
        _settings(),
        client,
        {"KEY_A": "key-a", "KEY_B": "key-b"},
    )
    asyncio.run(client.aclose())

    cheap = router.plan(
        {"model": "auto", "messages": [{"role": "user", "content": "hello"}]}
    )
    strong = router.plan(
        {
            "model": "auto",
            "messages": [
                {
                    "role": "user",
                    "content": "Prove the theorem and analyze complexity O(n log n)",
                }
            ],
        }
    )

    assert (cheap.candidates, cheap.tier, cheap.score) == (
        ["cheap-a"],
        "cheap",
        0,
    )
    assert (strong.candidates, strong.tier, strong.score) == (
        ["strong-b"],
        "strong",
        3,
    )
    assert router.plan({"model": "cheap"}) == router.plan(
        {"model": "cheap", "messages": []}
    )
    assert router.plan({"model": "strong"}).reasons == ["explicit_tier"]
    assert router.plan({"model": "cheap-a"}).reasons == ["pinned_model"]
    with pytest.raises(ModelNotFound, match="Available models: auto, cheap, strong"):
        router.plan({"model": "missing"})


@pytest.mark.asyncio
async def test_router_chat_passes_alias_model_id_and_timeout_to_provider_adapter():
    async with httpx.AsyncClient() as client:
        router = Router(
            _config(),
            _settings(),
            client,
            {"KEY_A": "key-a", "KEY_B": ""},
        )
    provider_chat = AsyncMock(return_value={"choices": []})
    router.adapters["mock-a"].chat = provider_chat
    payload = {"model": "cheap", "messages": []}

    result = await router.chat("cheap-a", payload, 2.5)

    assert result == {"choices": []}
    provider_chat.assert_awaited_once_with(payload, "small", 2.5)
    assert "mock-b" not in router.adapters


@pytest.mark.asyncio
async def test_router_open_stream_passes_first_chunk_timeout_and_sets_alias():
    async with httpx.AsyncClient() as client:
        router = Router(
            _config(),
            _settings(),
            client,
            {"KEY_A": "key-a", "KEY_B": "key-b"},
        )

    async def lines():
        if False:
            yield ""

    handle = StreamHandle(
        httpx.Response(200),
        lines=lines(),
    )
    open_stream = AsyncMock(return_value=handle)
    router.adapters["mock-a"].open_stream = open_stream
    payload = {"model": "cheap", "stream": True}

    result = await router.open_stream("cheap-a", payload, 4)

    assert result.alias == "cheap-a"
    open_stream.assert_awaited_once_with(payload, "small", 4, 15)


def test_extract_usage_uses_provider_counts_or_marks_fallback_estimate():
    payload = {"messages": [{"role": "user", "content": "hello there"}]}
    response = {
        "usage": {"prompt_tokens": 3, "completion_tokens": 4},
        "choices": [{"message": {"content": "answer text"}}],
    }

    assert extract_usage(response, payload) == (3, 4, False)

    response["usage"] = {"prompt_tokens": True, "completion_tokens": -1}
    assert extract_usage(response, payload) == (2, 2, True)


@pytest.mark.parametrize(
    ("failure", "expected_status", "expected_code"),
    [
        (
            AllProvidersFailed([Attempt("a", "provider-a", "error", status=503)]),
            502,
            "all_providers_failed",
        ),
        (
            AllProvidersFailed(
                [Attempt("a", "provider-a", "skipped")],
                retry_after_s=2.2,
            ),
            503,
            "providers_unavailable",
        ),
        (
            AllProvidersFailed([], deadline_hit=True),
            504,
            "gateway_timeout",
        ),
    ],
)
def test_all_failed_response_is_sanitized_and_carries_chain_headers(
    failure,
    expected_status,
    expected_code,
):
    response = all_failed_response(failure)

    assert response.status_code == expected_status
    assert response.body
    assert response.headers["X-Fallback-Chain"] == (
        "a:503" if expected_status == 502 else "a:skipped" if expected_status == 503 else ""
    )
    assert response.headers.get("Retry-After") == (
        "2.2" if expected_status == 503 else None
    )
    assert expected_code.encode() in response.body
    assert b"provider response" not in response.body
