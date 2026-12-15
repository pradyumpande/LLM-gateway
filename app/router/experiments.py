"""A/B routing: a stable hash of the request ID picks the variant.

The same request ID always gets the same variant, so a retry with the same
X-Request-Id lands in the same arm. Callers that choose their own request IDs
can therefore choose their variant: fine for an internal comparison, not for
anything adversarial.
"""

import hashlib

from app.config import ExperimentConfig, VariantConfig


def bucket(exp_name: str, request_id: str) -> int:
    """0-99, uniform over request IDs; salted by the experiment name so two
    experiments do not split the same requests the same way."""
    digest = hashlib.sha256(f"{exp_name}:{request_id}".encode()).hexdigest()
    return int(digest[:8], 16) % 100


def pick_variant(exp_name: str, exp: ExperimentConfig, request_id: str) -> VariantConfig:
    b = bucket(exp_name, request_id)
    acc = 0
    for variant in exp.variants:
        acc += variant.weight
        if b < acc:
            return variant
    return exp.variants[-1]
