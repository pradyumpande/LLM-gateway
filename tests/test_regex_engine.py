import pytest

from app.guardrails import verhoeff
from app.guardrails.pii import DEFAULT_ENTITIES, resolve_overlaps
from app.guardrails.regex_engine import RegexAnalyzer, luhn_ok

A = RegexAnalyzer()


def found(text):
    results = A.analyze(text=text, language="en", entities=DEFAULT_ENTITIES, score_threshold=0.5)
    return [(r.entity_type, text[r.start:r.end]) for r in resolve_overlaps(results)]


def test_valid_aadhaar_is_detected_and_invalid_check_digit_is_not():
    base = "23456789012"
    digits = base + verhoeff.check_digit(base)
    assert digits == "234567890124"
    valid = f"{digits[:4]} {digits[4:8]} {digits[8:]}"
    assert valid == "2345 6789 0124"
    assert ("AADHAAR", valid) in found(f"My Aadhaar is {valid}")

    wrong_last = str((int(digits[-1]) + 1) % 10)
    invalid = valid[:-1] + wrong_last
    assert not verhoeff.validate(digits[:-1] + wrong_last)
    assert all(kind != "AADHAAR" for kind, _ in found(f"My Aadhaar is {invalid}"))


@pytest.mark.parametrize(
    "phone",
    ["98765 43210", "+91 98765 43210", "+919876543210", "09876543210", "98765-43210"],
)
def test_indian_phone_formats_are_detected(phone):
    assert ("IN_PHONE", phone) in found(f"Call me on {phone} please")


def test_number_not_starting_with_6_to_9_is_not_a_phone():
    assert all(kind != "IN_PHONE" for kind, _ in found("Ref 12345 67890 attached"))


def test_pan_is_detected():
    assert ("IN_PAN", "ABCPE1234F") in found("PAN ABCPE1234F on file")


def test_email_is_detected():
    assert ("EMAIL_ADDRESS", "asha.rao@example.co.in") in found("Mail asha.rao@example.co.in today")


def test_valid_card_yields_exactly_one_credit_card():
    hits = found("Card 4111 1111 1111 1111 expires soon")
    assert [h for h in hits if h[0] == "CREDIT_CARD"] == [("CREDIT_CARD", "4111 1111 1111 1111")]
    assert len(hits) == 1


def test_luhn_invalid_16_digit_number_is_not_a_card():
    assert not luhn_ok("4111111111111112")
    assert all(kind != "CREDIT_CARD" for kind, _ in found("Card 4111 1111 1111 1112 here"))


def test_entities_filter_and_threshold_are_respected():
    text = "Call 98765 43210 or mail a@b.io"
    only_email = A.analyze(text=text, language="en", entities=["EMAIL_ADDRESS"])
    assert {r.entity_type for r in only_email} == {"EMAIL_ADDRESS"}
    # phones score 0.6, so a 0.7 threshold drops them
    strict = A.analyze(text=text, language="en", entities=DEFAULT_ENTITIES, score_threshold=0.7)
    assert {r.entity_type for r in strict} == {"EMAIL_ADDRESS"}
