from dataclasses import dataclass
from enum import Enum

from app.providers.base import ProviderError


class Action(Enum):
    RETRY_SAME = "retry_same"
    FALLBACK = "fallback"
    FATAL = "fatal"


class Scope(Enum):
    PROVIDER = "provider"
    MODEL = "model"
    NONE = "none"


def classify_error(error: ProviderError) -> tuple[Action, Scope]:
    if error.kind == "timeout":
        return Action.FALLBACK, Scope.PROVIDER
    if error.kind in ("network", "bad_response"):
        return Action.RETRY_SAME, Scope.PROVIDER

    status = error.status_code
    if status in (429, 404):
        return Action.FALLBACK, Scope.MODEL
    if status in (401, 403):
        return Action.FALLBACK, Scope.PROVIDER
    if status in (500, 502, 503):
        return Action.RETRY_SAME, Scope.PROVIDER
    if status == 408 or 500 <= status < 600:
        return Action.FALLBACK, Scope.PROVIDER
    return Action.FATAL, Scope.NONE


@dataclass
class Attempt:
    alias: str
    provider: str
    outcome: str
    status: int | None = None
    ms: int = 0
    detail: str = ""


def chain_string(attempts: list[Attempt]) -> str:
    return ">".join(
        f"{attempt.alias}:"
        f"{'skipped' if attempt.outcome == 'skipped' else attempt.status}"
        for attempt in attempts
    )


class AllProvidersFailed(Exception):
    def __init__(
        self,
        attempts: list[Attempt],
        *,
        deadline_hit: bool = False,
        retry_after_s: float | None = None,
    ) -> None:
        super().__init__("all providers failed")
        self.attempts = attempts
        self.deadline_hit = deadline_hit
        self.retry_after_s = retry_after_s

    @property
    def status(self) -> int:
        if self.deadline_hit:
            return 504
        if all(attempt.outcome == "skipped" for attempt in self.attempts):
            return 503
        return 502
