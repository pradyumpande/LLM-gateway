import pytest

from app.router.breaker import BreakerRegistry, CircuitBreaker, State


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def test_opens_at_failure_threshold_and_rejects_until_cooldown_expires():
    clock = FakeClock()
    breaker = CircuitBreaker(
        "provider-a",
        failure_threshold=2,
        cooldown_s=10,
        clock=clock,
    )

    breaker.record_failure()
    assert breaker.state is State.CLOSED
    assert breaker.consecutive_failures == 1

    breaker.record_failure()
    assert breaker.is_open()
    assert breaker.open_remaining_s() == 10
    assert breaker.snapshot()["stats"]["opened"] == 1
    assert breaker.allow() is False
    assert breaker.stats["rejected"] == 1

    clock.advance(10)
    assert breaker.is_open() is False
    assert breaker.allow() is True
    assert breaker.state is State.HALF_OPEN


def test_success_resets_the_consecutive_failure_count():
    clock = FakeClock()
    breaker = CircuitBreaker(
        "provider-a",
        failure_threshold=5,
        cooldown_s=10,
        clock=clock,
    )

    for _ in range(4):
        breaker.record_failure()
    breaker.record_success()
    for _ in range(4):
        breaker.record_failure()

    assert breaker.state is State.CLOSED
    assert breaker.consecutive_failures == 4


def test_half_open_grants_one_probe_and_lease_expires():
    clock = FakeClock()
    breaker = CircuitBreaker(
        "provider-a",
        failure_threshold=1,
        cooldown_s=5,
        probe_lease_s=3,
        clock=clock,
    )
    breaker.record_failure()
    clock.advance(5)

    results = [breaker.allow() for _ in range(10)]
    assert results.count(True) == 1
    assert results.count(False) == 9
    clock.advance(3)
    assert breaker.allow() is True

    breaker.record_success()
    assert breaker.state is State.CLOSED
    assert breaker.consecutive_failures == 0
    assert breaker.stats["success"] == 1


@pytest.mark.parametrize(
    ("retry_after_s", "expected_cooldown"),
    [(1, 5), (10, 10), (100, 20)],
)
def test_retry_after_is_clamped_to_cooldown_bounds(
    retry_after_s,
    expected_cooldown,
):
    clock = FakeClock()
    breaker = CircuitBreaker(
        "provider-a",
        failure_threshold=1,
        cooldown_s=5,
        max_cooldown_s=20,
        probe_lease_s=60,
        clock=clock,
    )
    breaker.record_failure(retry_after_s=retry_after_s)
    assert breaker.open_remaining_s() == expected_cooldown


def test_release_probe_allows_retry_and_probe_failure_reopens_with_fresh_cooldown():
    clock = FakeClock()
    breaker = CircuitBreaker(
        "provider-a",
        failure_threshold=1,
        cooldown_s=5,
        max_cooldown_s=20,
        probe_lease_s=60,
        clock=clock,
    )
    breaker.record_failure()
    clock.advance(5)
    assert breaker.allow() is True
    breaker.release_probe()
    assert breaker.allow() is True
    breaker.record_failure()

    assert breaker.state is State.OPEN
    assert breaker.open_remaining_s() == 5
    assert breaker.stats["opened"] == 2


def test_late_success_while_open_is_ignored_and_reset_preserves_stats():
    clock = FakeClock()
    breaker = CircuitBreaker(
        "provider-a",
        failure_threshold=1,
        cooldown_s=10,
        clock=clock,
    )
    breaker.record_failure()
    breaker.record_success()
    breaker.record_failure()

    assert breaker.state is State.OPEN
    assert breaker.consecutive_failures == 0
    assert breaker.stats["success"] == 0
    assert breaker.stats["failure"] == 2

    breaker.reset()
    assert breaker.state is State.CLOSED
    assert breaker.open_remaining_s() == 0
    assert breaker.stats == {
        "success": 0,
        "failure": 2,
        "rejected": 0,
        "opened": 1,
    }


def test_registry_has_independent_breakers_and_rejects_unknown_names():
    clock = FakeClock()
    registry = BreakerRegistry(
        ["provider-a", "provider-b"],
        failure_threshold=1,
        clock=clock,
    )
    registry.get("provider-a").record_failure()

    snapshot = registry.snapshot()
    assert snapshot["provider-a"]["state"] == "open"
    assert snapshot["provider-b"]["state"] == "closed"
    with pytest.raises(KeyError):
        registry.get("missing")
