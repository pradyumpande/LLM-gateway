import json
from pathlib import Path

import pytest

from app.guardrails.pii import DEFAULT_ENTITIES, build_analyzer, resolve_overlaps
from app.guardrails.regex_engine import RegexAnalyzer

CASES = Path(__file__).parent / "data" / "pii_cases.jsonl"
THRESHOLD = 0.5  # Settings.pii_score_threshold default


def test_build_analyzer_regex_mode_returns_regex_engine():
    assert isinstance(build_analyzer("regex"), RegexAnalyzer)


@pytest.mark.skipif(not CASES.exists(), reason="tests/data/pii_cases.jsonl not present")
def test_regex_engine_precision_and_recall_on_labelled_cases():
    analyzer = RegexAnalyzer()
    tp = fp = fn = 0
    misses = []
    for line in CASES.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        case = json.loads(line)
        text = case["text"]
        expected = {tuple(e) for e in case["entities"]}
        results = analyzer.analyze(
            text=text, language="en", entities=DEFAULT_ENTITIES, score_threshold=THRESHOLD
        )
        detected = {(r.entity_type, text[r.start:r.end]) for r in resolve_overlaps(results)}
        tp += len(detected & expected)
        fp += len(detected - expected)
        fn += len(expected - detected)
        misses += [("FP", d, text) for d in detected - expected]
        misses += [("FN", e, text) for e in expected - detected]

    precision = tp / (tp + fp) if tp + fp else 0.0
    recall = tp / (tp + fn) if tp + fn else 0.0
    print(f"regex PII: TP={tp} FP={fp} FN={fn} precision={precision:.3f} recall={recall:.3f}")
    for kind, pair, text in misses:
        print(kind, pair, repr(text))
    assert precision >= 0.85, misses
    assert recall >= 0.85, misses
