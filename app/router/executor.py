import asyncio
import logging
import math
import random
import time
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from app.providers.base import ProviderError
from app.router.breaker import BreakerRegistry
from app.router.errors import (
    Action,
    AllProvidersFailed,
    Attempt,
    Scope,
    classify_error,
)


log = logging.getLogger("gateway.executor")
MIN_REMAINING_S = 0.5


class Executor:
    def __init__(
        self,
        alias_provider: Mapping[str, str],
        breakers: BreakerRegistry,
        *,
        call_timeout: float,
        max_attempts: int,
        backoff_base: float,
        backoff_cap: float,
        penalty_default: float,
        penalty_max: float,
        penalty_404: float,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.alias_provider = alias_provider
        self.breakers = breakers
        self.call_timeout = call_timeout
        self.max_attempts = max_attempts
        self.backoff_base = backoff_base
        self.backoff_cap = backoff_cap
        self.penalty_default = penalty_default
        self.penalty_max = penalty_max
        self.penalty_404 = penalty_404
        self.clock = clock
        self.sleep = sleep
        self.penalty: dict[str, float] = {}

    def _backoff(self, n: int) -> float:
        return random.uniform(
            0.0,
            min(self.backoff_cap, self.backoff_base * 2 ** (n - 1)),
        )

    def _min_retry_after(self, candidates: list[str]) -> int | None:
        now = self.clock()
        remaining: list[float] = []
        for alias in candidates:
            remaining.append(
                self.breakers.get(self.alias_provider[alias]).open_remaining_s()
            )
            remaining.append(max(0.0, self.penalty.get(alias, 0.0) - now))
        positive = [seconds for seconds in remaining if seconds > 0]
        return max(1, math.ceil(min(positive))) if positive else None

    async def run(
        self,
        candidates: list[str],
        call: Callable[[str, float], Awaitable[Any]],
        deadline: float,
    ) -> tuple[str, Any, list[Attempt]]:
        """Call candidates in order; return the first success and its attempts."""
        attempts: list[Attempt] = []
        deadline_hit = False
        for alias in candidates:
            provider = self.alias_provider[alias]
            breaker = self.breakers.get(provider)
            for attempt_number in range(1, self.max_attempts + 1):
                remaining = deadline - self.clock()
                if remaining < MIN_REMAINING_S:
                    deadline_hit = True
                    break
                if self.penalty.get(alias, 0.0) > self.clock():
                    attempts.append(
                        Attempt(alias, provider, "skipped", detail="penalty")
                    )
                    break
                if not breaker.allow():
                    attempts.append(
                        Attempt(alias, provider, "skipped", detail="breaker_open")
                    )
                    break

                started = self.clock()
                try:
                    result = await call(
                        alias,
                        min(self.call_timeout, remaining),
                    )
                except ProviderError as error:
                    duration_ms = int((self.clock() - started) * 1000)
                    action, scope = classify_error(error)
                    if action is Action.FATAL:
                        breaker.release_probe()
                        raise

                    attempts.append(
                        Attempt(
                            alias,
                            provider,
                            "error",
                            error.status_code,
                            duration_ms,
                        )
                    )
                    log.warning(
                        "provider_error alias=%s provider=%s status=%s kind=%s",
                        alias,
                        provider,
                        error.status_code,
                        error.kind,
                    )
                    if scope is Scope.MODEL:
                        if error.status_code == 404:
                            penalty_s = self.penalty_404
                        else:
                            penalty_s = min(
                                self.penalty_max,
                                max(
                                    1.0,
                                    error.retry_after_s or self.penalty_default,
                                ),
                            )
                        self.penalty[alias] = self.clock() + penalty_s
                        breaker.record_success()
                        break

                    breaker.record_failure(error.retry_after_s)
                    if (
                        action is Action.RETRY_SAME
                        and attempt_number < self.max_attempts
                        and not breaker.is_open()
                    ):
                        delay = self._backoff(attempt_number)
                        if deadline - self.clock() > delay + MIN_REMAINING_S:
                            await self.sleep(delay)
                            continue
                    break
                except BaseException:
                    breaker.release_probe()
                    raise
                else:
                    breaker.record_success()
                    attempts.append(
                        Attempt(
                            alias,
                            provider,
                            "ok",
                            200,
                            int((self.clock() - started) * 1000),
                        )
                    )
                    return alias, result, attempts
            if deadline_hit:
                break

        raise AllProvidersFailed(
            attempts,
            deadline_hit=deadline_hit,
            retry_after_s=self._min_retry_after(candidates),
        )
