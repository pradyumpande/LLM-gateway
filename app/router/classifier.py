import re
from dataclasses import dataclass, field
from typing import Any


@dataclass
class RouteDecision:
    tier: str
    score: int
    reasons: list[str] = field(default_factory=list)


def message_text(message: dict[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            part.get("text", "")
            for part in content
            if isinstance(part, dict)
            and part.get("type") == "text"
            and isinstance(part.get("text", ""), str)
        )
    return ""


REASONING = re.compile(
    r"\b(?:prove|derive|analy[sz]e|step[- ]by[- ]step|trade-?offs?|"
    r"compare and contrast|design (?:a|an|the)|architect(?:ure)?|"
    r"optimi[sz]e|refactor|debug|evaluate|critique|root cause|"
    r"pros and cons|implement)\b",
    re.I,
)
CODE = [
    re.compile(pattern)
    for pattern in (
        r"```",
        r"\bdef \w+\(",
        r"\bclass \w+\s*[:({]",
        r"\bfunction\s*\w*\s*\(",
        r"=>\s*[{(]",
        r"#include\s*<",
        r"\bconsole\.log\(",
        r"Traceback \(most recent call last\)",
        r"\b(?:TypeError|SyntaxError|NullPointerException|Segmentation fault)\b",
        r"\bSELECT\b.{0,200}?\bFROM\b",
    )
]
MATH = re.compile(
    r"\b(?:integral|derivative|eigen\w*|matrix|probability|theorem|equation|"
    r"logarithm|complexity)\b|\bO\([^)]{1,20}\)|\d+\s*[\^*/]\s*\d+",
    re.I,
)
LONG_OUT = re.compile(
    r"\b(?:detailed|comprehensive|in[- ]depth|thorough|essay|full report|"
    r"long-form)\b",
    re.I,
)
SCAN_LIMIT = 20_000


def classify_request(
    payload: dict[str, Any],
    strong_threshold: int = 3,
) -> RouteDecision:
    messages = payload.get("messages") or []
    if not isinstance(messages, list):
        messages = []
    valid_messages = [message for message in messages if isinstance(message, dict)]
    last_user = next(
        (
            message_text(message)
            for message in reversed(valid_messages)
            if message.get("role") == "user"
        ),
        "",
    )
    scan = last_user[:SCAN_LIMIT]
    total_chars = sum(len(message_text(message)) for message in valid_messages)
    score = 0
    reasons: list[str] = []

    def add(points: int, reason: str) -> None:
        nonlocal score
        score += points
        reasons.append(f"{reason}+{points}")

    prompt_length = len(last_user)
    if prompt_length > 1500:
        add(2, "long_prompt")
    elif prompt_length > 500:
        add(1, "medium_prompt")
    if total_chars > 12_000:
        add(1, "long_context")
    if sum(message.get("role") != "system" for message in valid_messages) >= 8:
        add(1, "long_conversation")
    if any(pattern.search(scan) for pattern in CODE):
        add(2, "code")
    keywords = {
        "step-by-step"
        if match.group(0).lower() == "step by step"
        else match.group(0).lower()
        for match in REASONING.finditer(scan)
    }
    if keywords:
        add(min(3, len(keywords)), "reasoning(" + ",".join(sorted(keywords)[:3]) + ")")
    if MATH.search(scan):
        add(1, "math")
    max_tokens = payload.get("max_tokens") or payload.get("max_completion_tokens") or 0
    if (
        isinstance(max_tokens, int)
        and not isinstance(max_tokens, bool)
        and max_tokens >= 1500
    ) or LONG_OUT.search(scan):
        add(1, "long_output")
    if payload.get("tools") or payload.get("functions"):
        add(2, "tools")
    response_format = payload.get("response_format")
    if (
        isinstance(response_format, dict)
        and response_format.get("type") in ("json_schema", "json_object")
    ):
        add(1, "structured_output")

    return RouteDecision(
        "strong" if score >= strong_threshold else "cheap",
        score,
        reasons,
    )
