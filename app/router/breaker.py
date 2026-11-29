import time
from enum import Enum
from typing import Callable


class State(str, Enum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class CircuitBreaker:
    def __init__(
        self,
        name: str,
        failure_threshold: int = 5,
        cooldown_s: float = 30.0,
        max_cooldown_s: float = 300.0,
        probe_lease_s: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.name = name
        self.failure_threshold = failure_threshold
        self.cooldown_s = cooldown_s
        self.max_cooldown_s = max_cooldown_s
        self.probe_lease_s = probe_lease_s
        self.clock = clock
        self.state = State.CLOSED
        self.consecutive_failures = 0
        self.open_until = 0.0
        self._probe_started: float | None = None
        self.stats = {"success": 0, "failure": 0, "rejected": 0, "opened": 0}

    def is_open(self) -> bool:
        return self.state is State.OPEN and self.clock() < self.open_until

    def open_remaining_s(self) -> float:
        if self.state is not State.OPEN:
            return 0.0
        return max(0.0, self.open_until - self.clock())

    def allow(self) -> bool:
        now = self.clock()
        if self.state is State.OPEN:
            if now < self.open_until:
                self.stats["rejected"] += 1
                return False
            self.state, self._probe_started = State.HALF_OPEN, None
        if self.state is State.HALF_OPEN:
            if (
                self._probe_started is not None
                and now - self._probe_started < self.probe_lease_s
            ):
                self.stats["rejected"] += 1
                return False
            self._probe_started = now
            return True
        return True

    def record_success(self) -> None:
        if self.state is State.OPEN:
            return
        self.stats["success"] += 1
        self.consecutive_failures = 0
        self.state, self._probe_started = State.CLOSED, None

    def record_failure(self, retry_after_s: float | None = None) -> None:
        self.stats["failure"] += 1
        if self.state is State.OPEN:
            return
        if self.state is State.HALF_OPEN:
            self._open(retry_after_s)
            return
        self.consecutive_failures += 1
        if self.consecutive_failures >= self.failure_threshold:
            self._open(retry_after_s)

    def release_probe(self) -> None:
        """Release a granted probe when it ends without a breaker verdict."""
        if self.state is State.HALF_OPEN:
            self._probe_started = None

    def _open(self, retry_after_s: float | None) -> None:
        wait = self.cooldown_s
        if retry_after_s:
            wait = max(wait, min(retry_after_s, self.max_cooldown_s))
        self.state, self.open_until = State.OPEN, self.clock() + wait
        self._probe_started, self.consecutive_failures = None, 0
        self.stats["opened"] += 1

    def reset(self) -> None:
        self.state = State.CLOSED
        self.consecutive_failures = 0
        self._probe_started = None
        self.open_until = 0.0

    def snapshot(self) -> dict:
        return {
            "state": self.state.value,
            "consecutive_failures": self.consecutive_failures,
            "open_for_s": round(self.open_remaining_s(), 1),
            "stats": dict(self.stats),
        }


class BreakerRegistry:
    def __init__(self, names: list[str], **kwargs: object) -> None:
        self._breakers = {
            name: CircuitBreaker(name, **kwargs) for name in names
        }

    def get(self, name: str) -> CircuitBreaker:
        return self._breakers[name]

    def snapshot(self) -> dict:
        return {name: breaker.snapshot() for name, breaker in self._breakers.items()}
