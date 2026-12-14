import math
from typing import Any

from fastapi.responses import JSONResponse

from app.errors import openai_error
from app.router.classifier import message_text
from app.router.errors import AllProvidersFailed, Attempt, chain_string


def extract_usage(
    response: dict[str, Any],
    payload: dict[str, Any],
) -> tuple[int, int, bool]:
    usage = response.get("usage")
    if isinstance(usage, dict):
        prompt_tokens = usage.get("prompt_tokens")
        completion_tokens = usage.get("completion_tokens")
        if (
            isinstance(prompt_tokens, int)
            and not isinstance(prompt_tokens, bool)
            and prompt_tokens >= 0
            and isinstance(completion_tokens, int)
            and not isinstance(completion_tokens, bool)
            and completion_tokens >= 0
        ):
            return prompt_tokens, completion_tokens, False

    messages = payload.get("messages", [])
    prompt_chars = sum(
        len(message_text(message))
        for message in messages
        if isinstance(message, dict)
    )
    choices = response.get("choices")
    output = ""
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        message = choices[0].get("message")
        if isinstance(message, dict) and isinstance(message.get("content"), str):
            output = message["content"]
    return prompt_chars // 4, len(output) // 4, True


def note_attempts(st: Any, attempts: list[Attempt], *, stream: bool = False) -> None:
    """Record the provider attempts on request.state for the usage log."""
    tried = [a for a in attempts if a.outcome != "skipped"]
    st.fallback_chain = chain_string(attempts)
    st.attempts = len(tried)
    # For streams the provider time is the whole stream, so it is not tracked.
    st.provider_ms = None if stream else sum(a.ms for a in tried)


def all_failed_response(error: AllProvidersFailed) -> JSONResponse:
    code = {
        502: "all_providers_failed",
        503: "providers_unavailable",
        504: "gateway_timeout",
    }[error.status]
    headers = {"X-Fallback-Chain": chain_string(error.attempts)}
    if error.status == 503:
        # Retry-After must be a whole number of seconds.
        headers["Retry-After"] = str(math.ceil(error.retry_after_s or 5))
    return openai_error(
        error.status,
        "No provider could serve this request. Try again shortly.",
        "server_error",
        code,
        headers=headers,
    )
