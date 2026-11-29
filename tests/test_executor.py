import asyncio

import pytest

from app.providers.base import ProviderError
from app.router.breaker import BreakerRegistry, State
from app.router.errors import Action, AllProvidersFailed, Scope, classify_error
from app.router.executor import Executor


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _executor(
    clock: FakeClock,
    *,
    aliases: dict[str, str] | None = None,
    failure_threshold: int = 5,
    cooldown_s: float = 10,
    max_attempts: int = 2,
    backoff_base: float = 0.1,
    backoff_cap: float = 1,
    sleep=None,
) -> tuple[Executor, BreakerRegistry]:
    async def fake_sleep(seconds: float) -> None:
        clock.advance(seconds)

    alias_provider = aliases or {"a": "provider-a", "b": "provider-b"}
    breakers = BreakerRegistry(
        sorted(set(alias_provider.values())),
        failure_threshold=failure_threshold,
        cooldown_s=cooldown_s,
        clock=clock,
    )
    executor = Executor(
        alias_provider,
        breakers,
        call_timeout=5,
        max_attempts=max_attempts,
        backoff_base=backoff_base,
        backoff_cap=backoff_cap,
        penalty_default=10,
        penalty_max=60,
        penalty_404=300,
        clock=clock,
        sleep=sleep if sleep is not None else fake_sleep,
    )
    return executor, breakers


@pytest.mark.asyncio
async def test_retries_same_candidate_after_retryable_error(monkeypatch):
    clock = FakeClock()
    slept = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)
        clock.advance(seconds)

    executor, _ = _executor(clock, sleep=sleep)
    monkeypatch.setattr(
        "app.router.executor.random.uniform",
        lambda low, high: high if low <= high else low,
    )
    responses = iter(
        [
            ProviderError(503, "unavailable", True),
            {"id": "ok"},
        ]
    )
    calls = []

    async def call(alias: str, timeout: float):
        calls.append((alias, timeout))
        response = next(responses)
        if isinstance(response, ProviderError):
            raise response
        return response

    alias, result, attempts = await executor.run(["a"], call, deadline=20)

    assert alias == "a"
    assert result == {"id": "ok"}
    assert [attempt.outcome for attempt in attempts] == ["error", "ok"]
    assert [name for name, _ in calls] == ["a", "a"]
    assert len(slept) == 1
    assert 0 <= slept[0] <= executor.backoff_base


@pytest.mark.asyncio
async def test_does_not_backoff_after_failure_opens_breaker_and_falls_back():
    clock = FakeClock()
    executor, breakers = _executor(clock, failure_threshold=1)
    calls = []

    async def call(alias: str, timeout: float):
        calls.append((alias, timeout))
        if alias == "a":
            raise ProviderError(503, "unavailable", True)
        return {"alias": alias}

    alias, result, attempts = await executor.run(["a", "b"], call, deadline=20)

    assert (alias, result) == ("b", {"alias": "b"})
    assert [alias for alias, _ in calls] == ["a", "b"]
    assert all(timeout <= 5 for _, timeout in calls)
    assert attempts[0].outcome == "error"
    assert breakers.get("provider-a").state is State.OPEN


@pytest.mark.asyncio
async def test_model_penalty_skips_before_consuming_half_open_probe():
    clock = FakeClock()
    executor, breakers = _executor(
        clock,
        aliases={"a": "shared", "b": "shared"},
        failure_threshold=1,
        cooldown_s=5,
    )
    breaker = breakers.get("shared")
    breaker.record_failure()
    clock.advance(5)
    assert breaker.allow() is True
    breaker.release_probe()
    executor.penalty["a"] = clock() + 10
    calls = []

    async def call(alias: str, timeout: float):
        calls.append((alias, timeout))
        return {"alias": alias}

    alias, _, attempts = await executor.run(["a", "b"], call, deadline=20)

    assert alias == "b"
    assert [alias for alias, _ in calls] == ["b"]
    assert attempts[0].detail == "penalty"
    assert breaker.state is State.CLOSED


@pytest.mark.asyncio
async def test_fatal_provider_error_is_reraised_without_fallback():
    clock = FakeClock()
    executor, breakers = _executor(clock)
    expected = ProviderError(400, "invalid request")
    calls = []

    async def call(alias: str, timeout: float):
        calls.append((alias, timeout))
        raise expected

    with pytest.raises(ProviderError) as raised:
        await executor.run(["a", "b"], call, deadline=20)

    assert raised.value is expected
    assert [alias for alias, _ in calls] == ["a"]
    assert breakers.get("provider-a").state is State.CLOSED
    assert breakers.get("provider-a").stats["failure"] == 0


@pytest.mark.asyncio
async def test_cancellation_releases_half_open_probe():
    clock = FakeClock()
    executor, breakers = _executor(
        clock,
        aliases={"a": "shared"},
        failure_threshold=1,
        cooldown_s=5,
    )
    breaker = breakers.get("shared")
    breaker.record_failure()
    clock.advance(5)

    async def call(alias: str, timeout: float):
        assert alias == "a"
        assert timeout > 0
        raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await executor.run(["a"], call, deadline=20)

    assert breaker.state is State.HALF_OPEN
    assert breaker.allow() is True


@pytest.mark.asyncio
async def test_model_rate_limit_penalizes_alias_and_marks_provider_alive():
    clock = FakeClock()
    executor, breakers = _executor(
        clock,
        aliases={"a": "shared", "b": "shared"},
    )
    calls = []

    async def call(alias: str, timeout: float):
        calls.append((alias, timeout))
        if alias == "a":
            raise ProviderError(
                429,
                "rate limited",
                True,
                retry_after_s=3,
            )
        return {"alias": alias}

    alias, _, attempts = await executor.run(["a", "b"], call, deadline=20)

    assert alias == "b"
    assert [alias for alias, _ in calls] == ["a", "b"]
    assert executor.penalty["a"] == 3
    assert breakers.get("shared").state is State.CLOSED
    assert breakers.get("shared").stats["success"] == 2
    assert attempts[0].status == 429


def test_retry_after_is_the_nearest_candidate_recovery_delay():
    clock = FakeClock()
    executor, breakers = _executor(
        clock,
        failure_threshold=1,
        cooldown_s=10,
    )
    breakers.get("provider-a").record_failure()
    executor.penalty["b"] = clock() + 4.2

    assert executor._min_retry_after(["a", "b"]) == 5


@pytest.mark.asyncio
async def test_deadline_prevents_calls_when_less_than_minimum_remains():
    clock = FakeClock()
    executor, _ = _executor(clock)
    calls = []

    async def call(alias: str, timeout: float):
        calls.append((alias, timeout))
        return {"alias": alias}

    with pytest.raises(AllProvidersFailed) as raised:
        await executor.run(["a"], call, deadline=-1)

    assert calls == []
    assert raised.value.status == 504
    assert raised.value.deadline_hit is True


@pytest.mark.asyncio
async def test_rate_limits_penalize_only_alias_and_breaker_stays_closed():
    clock = FakeClock()
    executor, breakers = _executor(clock, aliases={"a": "shared"})
    breaker = breakers.get("shared")

    async def rate_limited(alias: str, timeout: float):
        raise ProviderError(429, "limited", True)

    for _ in range(10):
        with pytest.raises(AllProvidersFailed):
            await executor.run(["a"], rate_limited, deadline=100)
        assert breaker.state is State.CLOSED
        assert breaker.stats["failure"] == 0
        clock.advance(10.1)

    assert breaker.state is State.CLOSED
    assert breaker.stats["success"] == 10


@pytest.mark.asyncio
async def test_penalized_alias_is_skipped_until_fake_clock_passes_penalty():
    clock = FakeClock()
    executor, breakers = _executor(
        clock,
        aliases={"a": "shared", "b": "shared"},
    )
    calls = []

    async def call(alias: str, timeout: float):
        calls.append(alias)
        if alias == "a" and calls.count("a") == 1:
            raise ProviderError(429, "limited", True, retry_after_s=3)
        return {"alias": alias}

    alias, _, _ = await executor.run(["a", "b"], call, deadline=20)
    assert alias == "b"
    assert executor.penalty["a"] == 3

    with pytest.raises(AllProvidersFailed) as skipped:
        await executor.run(["a"], call, deadline=20)
    assert skipped.value.status == 503
    assert skipped.value.retry_after_s == 3
    assert calls == ["a", "b"]

    clock.advance(3.1)
    alias, result, _ = await executor.run(["a"], call, deadline=20)
    assert (alias, result) == ("a", {"alias": "a"})
    assert calls == ["a", "b", "a"]
    assert breakers.get("shared").state is State.CLOSED


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "penalty"),
    [
        (ProviderError(401, "unauthorized"), None),
        (ProviderError(504, "timed out", True, kind="timeout"), None),
        (ProviderError(404, "missing"), 300),
    ],
)
async def test_provider_and_model_failures_fallback_without_wrong_retry(
    error,
    penalty,
):
    clock = FakeClock()
    executor, breakers = _executor(clock, max_attempts=3)
    calls = []

    async def call(alias: str, timeout: float):
        calls.append(alias)
        if alias == "a":
            raise error
        return {"alias": alias}

    alias, result, attempts = await executor.run(["a", "b"], call, deadline=20)

    assert (alias, result) == ("b", {"alias": "b"})
    assert calls == ["a", "b"]
    assert [attempt.outcome for attempt in attempts] == ["error", "ok"]
    if penalty is None:
        assert "a" not in executor.penalty
        assert breakers.get("provider-a").stats["failure"] == 1
    else:
        assert executor.penalty["a"] == penalty
        assert breakers.get("provider-a").stats["failure"] == 0
        assert breakers.get("provider-a").stats["success"] == 1


@pytest.mark.asyncio
async def test_all_failed_and_all_open_candidates_have_distinct_statuses():
    clock = FakeClock()
    executor, breakers = _executor(clock, failure_threshold=1)

    async def unavailable(alias: str, timeout: float):
        raise ProviderError(503, "unavailable", True)

    with pytest.raises(AllProvidersFailed) as failed:
        await executor.run(["a", "b"], unavailable, deadline=20)
    assert failed.value.status == 502

    with pytest.raises(AllProvidersFailed) as open_breakers:
        await executor.run(["a", "b"], unavailable, deadline=20)
    assert open_breakers.value.status == 503
    assert open_breakers.value.retry_after_s == 10
    assert breakers.get("provider-a").state is State.OPEN


@pytest.mark.asyncio
async def test_half_open_probe_is_single_under_concurrent_executor_runs():
    clock = FakeClock()
    executor, breakers = _executor(
        clock,
        aliases={"primary": "primary", "fallback": "fallback"},
        failure_threshold=1,
        cooldown_s=5,
    )
    primary_breaker = breakers.get("primary")
    primary_breaker.record_failure()
    clock.advance(5)
    entered_provider = asyncio.Event()
    release_provider = asyncio.Event()
    primary_calls = []
    fallback_calls = []

    async def call(alias: str, timeout: float):
        if alias == "primary":
            primary_calls.append(alias)
            entered_provider.set()
            await release_provider.wait()
            return {"alias": alias}
        fallback_calls.append(alias)
        return {"alias": alias}

    tasks = [
        asyncio.create_task(
            executor.run(["primary", "fallback"], call, deadline=100)
        )
        for _ in range(20)
    ]
    await entered_provider.wait()
    results = await asyncio.gather(*tasks[1:])
    release_provider.set()
    results.insert(0, await tasks[0])

    assert len(primary_calls) == 1
    assert len(fallback_calls) == 19
    assert sum(alias == "primary" for alias, _, _ in results) == 1


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (ProviderError(400, "invalid"), (Action.FATAL, Scope.NONE)),
        (ProviderError(422, "invalid"), (Action.FATAL, Scope.NONE)),
        (ProviderError(413, "too large"), (Action.FATAL, Scope.NONE)),
        (ProviderError(429, "limited"), (Action.FALLBACK, Scope.MODEL)),
        (ProviderError(404, "missing"), (Action.FALLBACK, Scope.MODEL)),
        (ProviderError(401, "unauthorized"), (Action.FALLBACK, Scope.PROVIDER)),
        (ProviderError(403, "forbidden"), (Action.FALLBACK, Scope.PROVIDER)),
        (ProviderError(500, "error"), (Action.RETRY_SAME, Scope.PROVIDER)),
        (ProviderError(502, "error"), (Action.RETRY_SAME, Scope.PROVIDER)),
        (ProviderError(503, "error"), (Action.RETRY_SAME, Scope.PROVIDER)),
        (ProviderError(504, "timeout"), (Action.FALLBACK, Scope.PROVIDER)),
        (ProviderError(501, "unsupported"), (Action.FALLBACK, Scope.PROVIDER)),
        (
            ProviderError(502, "timeout", True, kind="timeout"),
            (Action.FALLBACK, Scope.PROVIDER),
        ),
        (
            ProviderError(504, "network", True, kind="network"),
            (Action.RETRY_SAME, Scope.PROVIDER),
        ),
    ],
)
def test_executor_uses_shared_error_classification(error, expected):
    assert classify_error(error) == expected
