from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import httpx

from app.config import ModelsConfig, Settings
from app.providers.openai_compat import OpenAICompatProvider, StreamHandle
from app.router.breaker import BreakerRegistry
from app.router.classifier import classify_request
from app.router.executor import Executor
from app.router.experiments import pick_variant


class ModelNotFound(Exception):
    pass


@dataclass
class RoutePlan:
    candidates: list[str]
    tier: str
    score: int | None
    reasons: list[str]
    variant: str | None = None  # "experiment:variant" when an A/B test chose the order


class Router:
    def __init__(
        self,
        cfg: ModelsConfig,
        settings: Settings,
        http_client: httpx.AsyncClient,
        env: Mapping[str, str | None],
    ) -> None:
        self.models = cfg.models
        self.tiers = cfg.routing.tiers
        self.strong_threshold = cfg.routing.strong_threshold
        self.experiments = {  # tier -> (name, experiment); validated: one per tier
            exp.applies_to_tier: (name, exp) for name, exp in cfg.experiments.items()
        }
        self.stream_first_chunk_timeout_s = settings.stream_first_chunk_timeout_s
        self.adapters = {
            name: OpenAICompatProvider(name, provider, api_key, http_client)
            for name, provider in cfg.providers.items()
            if (api_key := env.get(provider.api_key_env)) and api_key.strip()
        }
        self.alias_provider = {
            alias: model.provider for alias, model in self.models.items()
        }
        self.breakers = BreakerRegistry(
            list(self.adapters),
            failure_threshold=settings.breaker_failure_threshold,
            cooldown_s=settings.breaker_cooldown_s,
            max_cooldown_s=settings.breaker_max_cooldown_s,
        )
        self.executor = Executor(
            self.alias_provider,
            self.breakers,
            call_timeout=settings.provider_call_timeout_s,
            max_attempts=settings.max_attempts_per_candidate,
            backoff_base=settings.retry_backoff_base_s,
            backoff_cap=settings.retry_backoff_cap_s,
            penalty_default=settings.penalty_default_s,
            penalty_max=settings.penalty_max_s,
            penalty_404=settings.penalty_model_not_found_s,
            hedge_default_delay_s=settings.hedge_default_delay_s,
        )

    def plan(self, payload: dict[str, Any], request_id: str | None = None) -> RoutePlan:
        requested = payload["model"]
        if requested == "auto":
            decision = classify_request(payload, self.strong_threshold)
            return self._experiment(
                RoutePlan(
                    self.tiers[decision.tier],
                    decision.tier,
                    decision.score,
                    decision.reasons,
                ),
                request_id,
            )
        if requested in self.tiers:
            return self._experiment(
                RoutePlan(
                    self.tiers[requested],
                    requested,
                    None,
                    ["explicit_tier"],
                ),
                request_id,
            )
        # Pinned models are never part of an experiment: the client chose the model.
        if requested in self.models:
            return RoutePlan([requested], "pinned", None, ["pinned_model"])
        available = ", ".join(["auto", *self.tiers, *sorted(self.models)])
        raise ModelNotFound(
            f"Unknown model {requested!r}. Available models: {available}."
        )

    def _experiment(self, plan: RoutePlan, request_id: str | None) -> RoutePlan:
        found = self.experiments.get(plan.tier)
        if found is None or request_id is None:
            return plan
        name, exp = found
        variant = pick_variant(name, exp, request_id)
        plan.candidates = list(variant.candidates)
        plan.variant = f"{name}:{variant.name}"
        return plan

    async def chat(
        self,
        alias: str,
        payload: dict[str, Any],
        timeout: float,
    ) -> dict[str, Any]:
        model = self.models[alias]
        return await self.adapters[model.provider].chat(
            payload,
            model.model_id,
            timeout,
        )

    async def open_stream(
        self,
        alias: str,
        payload: dict[str, Any],
        timeout: float,
    ) -> StreamHandle:
        model = self.models[alias]
        handle = await self.adapters[model.provider].open_stream(
            payload,
            model.model_id,
            timeout,
            self.stream_first_chunk_timeout_s,
        )
        handle.alias = alias
        return handle