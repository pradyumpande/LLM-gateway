import re
from dataclasses import dataclass
from app.guardrails import verhoeff

I = re.IGNORECASE
EMAIL = re.compile(r"(?<![A-Za-z0-9._%+\-])[A-Za-z0-9._%+\-]{1,64}@[A-Za-z0-9\-]{1,63}"
                   r"(?:\.[A-Za-z0-9\-]{1,63}){0,5}\.[A-Za-z]{2,24}(?![A-Za-z0-9\-])", I)
AADHAAR = re.compile(r"(?<![0-9])[2-9][0-9]{3}[\s\-]?[0-9]{4}[\s\-]?[0-9]{4}(?![0-9])", I)
PHONE = re.compile(r"(?<![0-9])(?:(?:\+|00)91[\s\-]?|91[\s\-]?|0)?[6-9][0-9]{4}[\s\-]?[0-9]{5}(?![0-9])", I)
PAN = re.compile(r"\b[A-Z]{3}[ABCFGHLJPT][A-Z][0-9]{4}[A-Z]\b", I)
CARD = re.compile(r"(?<![0-9])[0-9](?:[ \-]?[0-9]){12,18}(?![0-9])", I)


@dataclass
class Finding:
    entity_type: str
    start: int
    end: int
    score: float


def luhn_ok(digits: str) -> bool:
    total, alt = 0, False
    for ch in reversed(digits):
        d = int(ch)
        if alt:
            d *= 2
            if d > 9:
                d -= 9
        total += d
        alt = not alt
    return total % 10 == 0


class RegexAnalyzer:
    """Drop-in for presidio's AnalyzerEngine: no NLP, no model download, tiny memory."""

    def analyze(self, text, language="en", entities=None, score_threshold=0.0, **_ignored):
        want = set(entities) if entities else None
        keep = lambda t: want is None or t in want
        out: list[Finding] = []
        if keep("EMAIL_ADDRESS"):
            out += [Finding("EMAIL_ADDRESS", m.start(), m.end(), 1.0) for m in EMAIL.finditer(text)]
        if keep("AADHAAR"):
            for m in AADHAAR.finditer(text):
                if verhoeff.validate(re.sub(r"[\s\-]", "", m.group())):
                    out.append(Finding("AADHAAR", m.start(), m.end(), 1.0))
        if keep("IN_PHONE"):
            out += [Finding("IN_PHONE", m.start(), m.end(), 0.6) for m in PHONE.finditer(text)]
        if keep("IN_PAN"):
            out += [Finding("IN_PAN", m.start(), m.end(), 0.85) for m in PAN.finditer(text)]
        if keep("CREDIT_CARD"):
            for m in CARD.finditer(text):
                digits = re.sub(r"[ \-]", "", m.group())
                if 13 <= len(digits) <= 19 and luhn_ok(digits):
                    out.append(Finding("CREDIT_CARD", m.start(), m.end(), 1.0))
        return [f for f in out if f.score >= score_threshold]
