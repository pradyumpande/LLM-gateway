import asyncio
import logging
import math
import random
import time
from collections import deque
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
        hedge_default_delay_s: float = 1.5,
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
        self.hedge_default_delay_s = hedge_default_delay_s
        self.clock = clock
        self.sleep = sleep
        self.penalty: dict[str, float] = {}
        self.latencies: dict[str, deque[float]] = {}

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

    def _hedge_delay(self, provider: str) -> float:
        samples = self.latencies.get(provider)
        if samples is None or len(samples) < 20:
            return self.hedge_default_delay_s
        ordered = sorted(samples)
        p95 = ordered[math.ceil(0.95 * len(ordered)) - 1]
        return max(0.3, p95)

    async def hedged(
        self,
        first_alias: str,
        second_alias: str,
        call_once: Callable[[str], Awaitable[Any]],
        delay: float,
    ) -> Any:
        first = asyncio.create_task(
            call_once(first_alias),
            name=f"gateway-hedge-{first_alias}",
        )
        tasks = {first}
        try:
            done, _ = await asyncio.wait({first}, timeout=delay)
            if done:
                return first.result()

            log.info(
                "hedged=true primary=%s secondary=%s delay_s=%.3f",
                first_alias,
                second_alias,
                delay,
            )
            second = asyncio.create_task(
                call_once(second_alias),
                name=f"gateway-hedge-{second_alias}",
            )
            tasks.add(second)
            pending = set(tasks)
            last_error: BaseException | None = None
            while pending:
                done, pending = await asyncio.wait(
                    pending,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in done:
                    if task.cancelled():
                        raise asyncio.CancelledError
                    error = task.exception()
                    if error is not None and not isinstance(error, ProviderError):
                        raise error
                    if (
                        isinstance(error, ProviderError)
                        and classify_error(error)[0] is Action.FATAL
                    ):
                        raise error
                for task in done:
                    if task.exception() is None:
                        result = task.result()
                        if result is not None:
                            return result
                    else:
                        last_error = task.exception()
            if last_error is not None:
                raise last_error
            return None
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def run(
        self,
        candidates: list[str],
        call: Callable[[str, float], Awaitable[Any]],
        deadline: float,
        *,
        hedge: bool = False,
    ) -> tuple[str, Any, list[Attempt]]:
        """Call candidates in order; return the first success and its attempts."""
        attempts: list[Attempt] = []
        deadline_hit = False
        call_counts: dict[str, int] = {}
        last_errors: dict[str, ProviderError] = {}
        skipped_aliases: set[str] = set()

        async def call_once(alias: str) -> tuple[str, Any] | None:
            nonlocal deadline_hit
            provider = self.alias_provider[alias]
            breaker = self.breakers.get(provider)
            remaining = deadline - self.clock()
            if remaining < MIN_REMAINING_S:
                deadline_hit = True
                return None
            if self.penalty.get(alias, 0.0) > self.clock():
                attempts.append(
                    Attempt(alias, provider, "skipped", detail="penalty")
                )
                skipped_aliases.add(alias)
                return None
            if not breaker.allow():
                attempts.append(
                    Attempt(alias, provider, "skipped", detail="breaker_open")
                )
                skipped_aliases.add(alias)
                return None

            started = self.clock()
            call_counts[alias] = call_counts.get(alias, 0) + 1
            try:
                result = await call(alias, min(self.call_timeout, remaining))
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
                last_errors[alias] = error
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
                else:
                    breaker.record_failure(error.retry_after_s)
                raise
            except BaseException:
                breaker.release_probe()
                raise
            else:
                elapsed = max(0.0, self.clock() - started)
                breaker.record_success()
                attempts.append(
                    Attempt(
                        alias,
                        provider,
                        "ok",
                        200,
                        int(elapsed * 1000),
                    )
                )
                self.latencies.setdefault(provider, deque(maxlen=200)).append(
                    elapsed
                )
                last_errors.pop(alias, None)
                return alias, result

        if hedge and len(candidates) > 1:
            first_alias, second_alias = candidates[:2]
            provider = self.alias_provider[first_alias]
            try:
                winner = await self.hedged(
                    first_alias,
                    second_alias,
                    call_once,
                    self._hedge_delay(provider),
                )
            except ProviderError as error:
                if classify_error(error)[0] is Action.FATAL:
                    raise
            else:
                if winner is not None:
                    alias, result = winner
                    return alias, result, attempts

        for alias in candidates:
            provider = self.alias_provider[alias]
            breaker = self.breakers.get(provider)
            if alias in skipped_aliases:
                continue
            error = last_errors.get(alias)
            attempt_number = call_counts.get(alias, 0) + 1
            if error is not None:
                action, scope = classify_error(error)
                if scope is Scope.MODEL or action is Action.FALLBACK:
                    continue
                if (
                    action is not Action.RETRY_SAME
                    or attempt_number > self.max_attempts
                    or breaker.is_open()
                ):
                    continue
                delay = self._backoff(call_counts[alias])
                if deadline - self.clock() > delay + MIN_REMAINING_S:
                    await self.sleep(delay)
                else:
                    continue

            while call_counts.get(alias, 0) < self.max_attempts:
                try:
                    result = await call_once(alias)
                except ProviderError as error:
                    action, scope = classify_error(error)
                    if action is Action.FATAL:
                        raise
                    if scope is Scope.MODEL:
                        break
                    if (
                        action is Action.RETRY_SAME
                        and call_counts.get(alias, 0) < self.max_attempts
                        and not breaker.is_open()
                    ):
                        delay = self._backoff(call_counts[alias])
                        if deadline - self.clock() > delay + MIN_REMAINING_S:
                            await self.sleep(delay)
                            continue
                    break
                else:
                    if result is not None:
                        return result[0], result[1], attempts
                    break
            if deadline_hit:
                break

        raise AllProvidersFailed(
            attempts,
            deadline_hit=deadline_hit,
            retry_after_s=self._min_retry_after(candidates),
        )
