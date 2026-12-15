"""Output guardrail tests with the real Presidio analyzer (session fixture)."""

from types import SimpleNamespace

import pytest

from app.config import PROJECT_ROOT
from app.guardrails.output import SECRET_RX, apply_output_policy, load_output_rules

SETTINGS = SimpleNamespace(
    pii_entities=["EMAIL_ADDRESS", "IN_PHONE"],
    pii_score_threshold=0.5,
    output_scan_max_chars=10_000,
    output_replacement_text="withheld",
)
RULES = load_output_rules(PROJECT_ROOT / "config" / "output_rules.yaml")
FAKE_AWS = "AKIA" + "IOSFODNN7EXAMPLE"  # AWS's documented example key, split for scanners

# (sentence, finding key, raw value, placeholder)
CASES = [
    ("Write to raj.kumar@example.com today.", "EMAIL_ADDRESS", "raj.kumar@example.com", "<EMAIL_1>"),
    ("Call +91 98765 43210 now.", "IN_PHONE", "98765 43210", "<PHONE_1>"),
    (f"The key is {FAKE_AWS} ok.", "SECRET:AWS_KEY", FAKE_AWS, "<SECRET_1>"),
    ("You should buy bitcoin.", "RULE:off_topic_crypto", "bitcoin", "<REMOVED_1>"),
]
ALL = " ".join(case[0] for case in CASES)


def _resp(*contents):
    return {"choices": [{"index": i, "message": {"role": "assistant", "content": c}}
                        for i, c in enumerate(contents)]}


def _content(resp, i=0):
    return resp["choices"][i]["message"]["content"]


def _apply(resp, action, analyzer, settings=SETTINGS, rules=RULES):
    return apply_output_policy(resp, action, analyzer, rules, settings)


# ---------------------------------------------------------------- flag


@pytest.mark.parametrize("text, key, raw, _placeholder", CASES)
def test_flag_returns_same_object_and_counts_types_only(analyzer, text, key, raw, _placeholder):
    resp = _resp(text)
    out, taken, findings = _apply(resp, "flag", analyzer)
    assert out is resp
    assert taken == "flagged"
    assert findings == {key: 1}
    assert raw not in repr(findings)


# ---------------------------------------------------------------- redact


@pytest.mark.parametrize("text, key, raw, placeholder", CASES)
def test_redact_replaces_each_finding_with_a_placeholder(analyzer, text, key, raw, placeholder):
    resp = _resp(text)
    out, taken, findings = _apply(resp, "redact", analyzer)
    assert taken == "redacted" and findings == {key: 1}
    assert placeholder in _content(out)
    assert raw not in _content(out)
    assert _content(resp) == text  # original not mutated


def test_redact_numbering_is_consistent_across_choices(analyzer):
    resp = _resp(ALL, f"again raj.kumar@example.com and {FAKE_AWS}, also ops@example.com")
    out, _, findings = _apply(resp, "redact", analyzer)
    first, second = _content(out, 0), _content(out, 1)
    for _, _, raw, placeholder in CASES:
        assert placeholder in first and raw not in first
    # same value -> same placeholder in every choice; a new value gets the next number
    assert second == "again <EMAIL_1> and <SECRET_1>, also <EMAIL_2>"
    assert findings["EMAIL_ADDRESS"] == 3
    assert _content(resp, 1).startswith("again raj.kumar")  # original untouched


# ---------------------------------------------------------------- replace


def test_replace_swaps_every_choice(analyzer):
    out, taken, _ = _apply(_resp(ALL, "a clean second choice", "Mail ops@example.com"), "replace", analyzer)
    assert taken == "replaced"
    assert [_content(out, i) for i in range(3)] == ["withheld"] * 3


# ---------------------------------------------------------------- clean and odd shapes


@pytest.mark.parametrize("action", ["flag", "redact", "replace"])
def test_clean_text_has_no_findings(analyzer, action):
    resp = _resp("The capital of France is Paris.")
    out, taken, findings = _apply(resp, action, analyzer)
    assert (out, taken, findings) == (resp, "none", {})


@pytest.mark.parametrize(
    "resp",
    [
        {"choices": []},
        {"choices": [{"message": {"role": "assistant", "content": None}}]},
        {"choices": [{"message": {"role": "assistant", "tool_calls": []}}]},
        {"choices": [{"message": None}]},
        {},
    ],
)
def test_odd_response_shapes_do_not_crash(analyzer, resp):
    out, taken, findings = _apply(resp, "redact", analyzer)
    assert (out, taken, findings) == (resp, "none", {})


# ---------------------------------------------------------------- too long to scan


@pytest.mark.parametrize(
    "action, taken, content",
    [
        ("flag", "flagged", "this text is longer than ten characters"),
        ("redact", "redacted", "withheld"),  # fail closed
        ("replace", "replaced", "withheld"),
    ],
)
def test_unscannable_text(analyzer, action, taken, content):
    settings = SimpleNamespace(**{**vars(SETTINGS), "output_scan_max_chars": 10})
    out, got, findings = _apply(_resp("this text is longer than ten characters"), action, analyzer, settings)
    assert findings == {"UNSCANNABLE:too_long": 1}
    assert got == taken and _content(out) == content


# ---------------------------------------------------------------- secret regexes


def _secret_hits(text):
    return sorted(name for name, rx in SECRET_RX.items() if rx.search(text))


@pytest.mark.parametrize(
    "text, expected",
    [
        (f"key {FAKE_AWS} here", ["AWS_KEY"]),
        ("token ghp_" + "A1b2C3d4E5" * 3 + "F6g7H8 end", ["GITHUB_TOKEN"]),
        ("jwt eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcdefghijklmnop", ["JWT"]),
        ("groq gsk_" + "x" * 24, ["API_KEY"]),
        ("ours gw_" + "AbC123_-" * 4, ["API_KEY"]),
    ],
)
def test_secret_patterns_match(text, expected):
    assert _secret_hits(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "open the task-manager and end the process",
        "sk-short",
        "The quick brown fox jumps over the lazy dog; Asking about AKIA is fine.",
        "eyJ alone is not a token",
    ],
)
def test_secret_patterns_ignore_ordinary_text(text):
    assert _secret_hits(text) == []


# ---------------------------------------------------------------- rules file


def test_invalid_rule_fails_at_startup_naming_the_rule(tmp_path):
    path = tmp_path / "rules.yaml"
    path.write_text(
        "rules:\n  - {name: fine, pattern: 'ok'}\n  - {name: broken_rule, pattern: '(unclosed'}\n",
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match="broken_rule"):
        load_output_rules(path)


def test_rule_without_pattern_fails_at_startup(tmp_path):
    path = tmp_path / "rules.yaml"
    path.write_text("rules:\n  - {name: no_pattern}\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="no_pattern"):
        load_output_rules(path)
