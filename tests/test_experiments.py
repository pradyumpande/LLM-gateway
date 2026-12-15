"""A/B routing: variant choice, config validation, and where experiments apply."""

import asyncio
import uuid
from types import SimpleNamespace

import httpx
import pytest

import app.config as app_config
from app.config import (
    ExperimentConfig,
    ModelConfig,
    ModelsConfig,
    ProviderConfig,
    RoutingConfig,
    VariantConfig,
    validate_config,
)
from app.router import Router
from app.router.experiments import bucket, pick_variant

EXP = ExperimentConfig(
    applies_to_tier="cheap",
    variants=[
        VariantConfig(name="control", weight=90, candidates=["cheap-a", "cheap-b"]),
        VariantConfig(name="treatment", weight=10, candidates=["cheap-b", "cheap-a"]),
    ],
)


def _config(experiments=None, **routing):
    return ModelsConfig(
        providers={
            "p-a": ProviderConfig(base_url="http://a.invalid/v1", api_key_env="KEY_A"),
            "p-b": ProviderConfig(base_url="http://b.invalid/v1", api_key_env="KEY_B"),
        },
        models={
            "cheap-a": ModelConfig(provider="p-a", model_id="a"),
            "cheap-b": ModelConfig(provider="p-b", model_id="b"),
            "strong-b": ModelConfig(provider="p-a", model_id="big"),
        },
        routing=RoutingConfig(
            strong_threshold=routing.get("strong_threshold", 3),
            tiers={"cheap": ["cheap-a", "cheap-b"], "strong": ["strong-b"]},
        ),
        experiments={"cheap_order_test": EXP} if experiments is None else experiments,
    )


# ---------------------------------------------------------------- variant choice


def test_same_request_id_always_gets_the_same_variant():
    for _ in range(200):
        rid = uuid.uuid4().hex
        first = pick_variant("cheap_order_test", EXP, rid).name
        assert all(pick_variant("cheap_order_test", EXP, rid).name == first for _ in range(5))


def test_10k_random_ids_split_close_to_90_10():
    ids = [uuid.uuid4().hex for _ in range(10_000)]
    treatment = sum(pick_variant("cheap_order_test", EXP, rid).name == "treatment" for rid in ids)
    assert 800 <= treatment <= 1200  # 10% +- 2 points (expected sd is 0.3 points)


def test_buckets_depend_on_the_experiment_name():
    ids = [uuid.uuid4().hex for _ in range(500)]
    assert [bucket("exp-1", i) for i in ids] != [bucket("exp-2", i) for i in ids]


def test_zero_weight_variant_is_never_picked():
    exp = ExperimentConfig(applies_to_tier="cheap", variants=[
        VariantConfig(name="off", weight=0, candidates=["cheap-b"]),
        VariantConfig(name="all", weight=100, candidates=["cheap-a"]),
    ])
    assert {pick_variant("x", exp, uuid.uuid4().hex).name for _ in range(500)} == {"all"}


# ---------------------------------------------------------------- startup validation


def _validate(cfg, env=None):
    return validate_config(cfg, env or {"KEY_A": "k", "KEY_B": "k"})


@pytest.fixture(autouse=True)
def _all_priced(monkeypatch):
    monkeypatch.setattr(app_config, "pricing_aliases", lambda: frozenset({"cheap-a", "cheap-b", "strong-b"}))


@pytest.mark.parametrize(
    ("variants", "tier", "message"),
    [
        ([("a", 90, ["cheap-a"]), ("b", 20, ["cheap-b"])], "cheap", "sum to 110, not 100"),
        ([("a", 50, ["cheap-a"]), ("a", 50, ["cheap-b"])], "cheap", "names must be unique"),
        ([("a", 100, ["nope"])], "cheap", "unknown model alias 'nope'"),
        ([("a", 100, ["cheap-a"])], "medium", "unknown tier 'medium'"),
    ],
)
def test_invalid_experiments_fail_at_startup(variants, tier, message):
    exp = ExperimentConfig(applies_to_tier=tier, variants=[
        VariantConfig(name=n, weight=w, candidates=c) for n, w, c in variants
    ])
    with pytest.raises(ValueError, match=message):
        _validate(_config({"e": exp}))


def test_two_experiments_on_one_tier_are_rejected():
    with pytest.raises(ValueError, match="one experiment per tier"):
        _validate(_config({"e1": EXP, "e2": EXP}))


def test_variant_candidates_without_api_keys_are_dropped():
    validated = _validate(_config(), {"KEY_A": "k", "KEY_B": ""})
    [control, treatment] = validated.experiments["cheap_order_test"].variants
    assert control.candidates == ["cheap-a"] and treatment.candidates == ["cheap-a"]


def test_variant_left_with_no_models_fails():
    exp = ExperimentConfig(applies_to_tier="cheap", variants=[
        VariantConfig(name="a", weight=50, candidates=["cheap-a"]),
        VariantConfig(name="b", weight=50, candidates=["cheap-b"]),
    ])
    with pytest.raises(ValueError, match="variant 'b' has no models"):
        _validate(_config({"e": exp}), {"KEY_A": "k", "KEY_B": ""})


def test_yaml_configs_are_valid():
    for name in ("models.yaml", "models.mock.yaml"):
        cfg = app_config.load_models_config(app_config.PROJECT_ROOT / "config" / name)
        assert "cheap_order_test" in cfg.experiments


# ---------------------------------------------------------------- where it applies


def _router(cfg):
    client = httpx.AsyncClient()
    settings = SimpleNamespace(
        breaker_failure_threshold=5, breaker_cooldown_s=30, breaker_max_cooldown_s=300,
        provider_call_timeout_s=30, stream_first_chunk_timeout_s=15, hedge_default_delay_s=1.5,
        max_attempts_per_candidate=2, retry_backoff_base_s=0.25, retry_backoff_cap_s=2,
        penalty_default_s=10, penalty_max_s=60, penalty_model_not_found_s=300,
    )
    router = Router(cfg, settings, client, {"KEY_A": "k", "KEY_B": "k"})
    asyncio.run(client.aclose())
    return router


def _rid_for(variant_name):
    while True:
        rid = uuid.uuid4().hex
        if pick_variant("cheap_order_test", EXP, rid).name == variant_name:
            return rid


def test_tier_plan_takes_the_variant_candidates():
    router = _router(_config())
    plan = router.plan({"model": "cheap"}, _rid_for("treatment"))
    assert plan.candidates == ["cheap-b", "cheap-a"]
    assert plan.variant == "cheap_order_test:treatment"
    assert router.plan({"model": "cheap"}, _rid_for("control")).candidates == ["cheap-a", "cheap-b"]


def test_auto_routed_to_the_tier_is_in_the_experiment():
    router = _router(_config())
    plan = router.plan({"model": "auto", "messages": [{"role": "user", "content": "hi"}]}, _rid_for("treatment"))
    assert plan.tier == "cheap" and plan.variant == "cheap_order_test:treatment"


def test_pinned_models_and_other_tiers_are_never_in_an_experiment():
    router = _router(_config())
    rid = _rid_for("treatment")
    pinned = router.plan({"model": "cheap-a"}, rid)
    strong = router.plan({"model": "strong"}, rid)
    assert pinned.candidates == ["cheap-a"] and pinned.variant is None
    assert strong.candidates == ["strong-b"] and strong.variant is None


def test_no_request_id_means_no_experiment():
    plan = _router(_config()).plan({"model": "cheap"})
    assert plan.variant is None and plan.candidates == ["cheap-a", "cheap-b"]
