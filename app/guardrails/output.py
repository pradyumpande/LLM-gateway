"""Output guardrail: scan model responses for PII, secrets and blocklisted terms.

Per-team policy (teams.output_action):
    off      no scanning
    flag     response unchanged; finding recorded (usage row + audit event)
    redact   sensitive spans replaced with placeholders (<EMAIL_1>, <SECRET_1>, ...)
    replace  whole response replaced with OUTPUT_REPLACEMENT_TEXT

Scanned: choices[*].message.content of non-streaming responses.
Not scanned: streamed responses (redact/replace teams cannot stream; flag teams
stream unscanned) and tool-call arguments.
"""

import copy
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import yaml

from app.guardrails.pii import MaskState, mask_text, resolve_overlaps

OUTPUT_ACTIONS = ("off", "flag", "redact", "replace")

SECRET_PATTERNS = {
    "AWS_KEY": r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b",
    "PRIVATE_KEY": r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP )?PRIVATE KEY(?: BLOCK)?-----",
    "GITHUB_TOKEN": r"\bgh[pousr]_[A-Za-z0-9]{36,}\b",
    "SLACK_TOKEN": r"\bxox[abprs]-[A-Za-z0-9\-]{10,}\b",
    "GOOGLE_KEY": r"\bAIza[0-9A-Za-z_\-]{35}\b",
    "API_KEY": r"\b(?:sk|gsk|gw)[-_][A-Za-z0-9_\-]{20,}\b",  # includes this gateway's own keys
    "JWT": r"\beyJ[A-Za-z0-9_\-]{10,}\.eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\b",
}
SECRET_RX = {name: re.compile(pattern) for name, pattern in SECRET_PATTERNS.items()}

Rules = list[tuple[str, re.Pattern]]


def load_output_rules(path: str | Path) -> Rules:
    """Compile the blocklist. A bad rule fails at startup, not in production."""
    with open(path, encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    rules: Rules = []
    for rule in cfg.get("rules") or []:
        try:
            rules.append((rule["name"], re.compile(rule["pattern"], re.I)))
        except (re.error, KeyError, TypeError) as exc:
            raise RuntimeError(f"bad output rule {rule!r}: {exc}") from exc
    return rules


@dataclass
class OutputScan:
    counts: dict = field(default_factory=dict)  # type -> count (types only, never values)
    results: list = field(default_factory=list)  # non-overlapping spans, for masking
    too_long: bool = False


def _span(entity_type: str, match: re.Match) -> SimpleNamespace:
    # resolve_overlaps/mask_text only need these four attributes.
    return SimpleNamespace(entity_type=entity_type, start=match.start(), end=match.end(), score=1.0)


def scan_text(analyzer, text: str, rules: Rules, *, entities, threshold, max_chars) -> OutputScan:
    if len(text) > max_chars:
        return OutputScan(too_long=True)
    spans = list(
        analyzer.analyze(text=text, language="en", entities=entities, score_threshold=threshold)
    )
    counts = Counter(r.entity_type for r in spans)
    for name, rx in SECRET_RX.items():
        for m in rx.finditer(text):
            spans.append(_span("SECRET", m))
            counts[f"SECRET:{name}"] += 1
    for name, rx in rules:
        for m in rx.finditer(text):
            spans.append(_span("BLOCKED", m))
            counts[f"RULE:{name}"] += 1
    return OutputScan(dict(counts), resolve_overlaps(spans))


def apply_output_policy(
    resp: dict, action: str, analyzer, rules: Rules, settings
) -> tuple[dict, str, dict[str, int]]:
    """Sync and CPU-bound: call via asyncio.to_thread.

    Returns (response, taken, findings); taken is none|flagged|redacted|replaced.
    The input response is never mutated.
    """
    texts: list[tuple[int, str]] = []
    for i, choice in enumerate(resp.get("choices") or []):
        content = ((choice or {}).get("message") or {}).get("content")
        if isinstance(content, str) and content:
            texts.append((i, content))

    scans: dict[int, OutputScan] = {}
    totals: Counter = Counter()
    for i, text in texts:
        scan = scan_text(
            analyzer, text, rules,
            entities=settings.pii_entities,
            threshold=settings.pii_score_threshold,
            max_chars=settings.output_scan_max_chars,
        )
        scans[i] = scan
        totals.update(scan.counts)
        if scan.too_long:
            totals["UNSCANNABLE:too_long"] += 1

    if not totals:
        return resp, "none", {}
    findings = dict(totals)
    if action == "flag":
        return resp, "flagged", findings

    out = copy.deepcopy(resp)
    if action == "replace":
        for i, _ in texts:
            out["choices"][i]["message"]["content"] = settings.output_replacement_text
        return out, "replaced", findings

    state = MaskState()  # shared across choices: same value -> same placeholder
    for i, text in texts:
        out["choices"][i]["message"]["content"] = (
            settings.output_replacement_text  # unscannable: fail closed
            if scans[i].too_long
            else mask_text(text, scans[i].results, state)
        )
    return out, "redacted", findings
