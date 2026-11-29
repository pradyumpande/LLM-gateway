import time

from app.router.classifier import classify_request, message_text


def _request(text: str, **fields):
    return {
        "messages": [{"role": "user", "content": text}],
        **fields,
    }


def test_plain_factual_and_arithmetic_requests_are_cheap():
    assert classify_request(_request("What is the capital of France?")).score == 0
    arithmetic = classify_request(_request("What is 2+2?"))
    assert arithmetic.tier == "cheap"
    assert arithmetic.score == 0
    assert arithmetic.reasons == []


def test_reasoning_and_asymptotic_math_add_explainable_scores():
    decision = classify_request(
        _request(
            "Explain step by step why quicksort is O(n log n) "
            "on average and prove it"
        )
    )

    assert decision.tier == "strong"
    assert decision.score == 3
    assert decision.reasons == [
        "reasoning(prove,step-by-step)+2",
        "math+1",
    ]


def test_classifier_accounts_for_code_tools_output_and_conversation_depth():
    code = classify_request(_request("Debug this: Traceback (most recent call last)"))
    assert code.score == 3
    assert "code+2" in code.reasons
    assert "reasoning(debug)+1" in code.reasons

    tools = classify_request(_request("Find the invoice", tools=[{"type": "function"}]))
    assert tools.score == 2
    assert tools.reasons == ["tools+2"]

    structured = classify_request(
        _request(
            "Extract the requested fields",
            response_format={"type": "json_object"},
        )
    )
    assert structured.reasons == ["structured_output+1"]

    conversation = {
        "messages": [
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "hi"},
        ]
        * 4
        + [{"role": "user", "content": "Quick factual question"}]
    }
    assert "long_conversation+1" in classify_request(conversation).reasons


def test_content_parts_extract_only_text():
    assert message_text(
        {
            "content": [
                {"type": "text", "text": "first"},
                {"type": "image_url", "image_url": {"url": "ignored"}},
                {"type": "text", "text": "second"},
            ]
        }
    ) == "first\nsecond"


def test_tools_fenced_code_and_max_tokens_add_points_independently():
    tools = classify_request(
        _request("Find the invoice", tools=[{"type": "function"}])
    )
    fenced_code = classify_request(_request("Review this:\n```python\nx = 1\n```"))
    max_tokens = classify_request(_request("hello", max_tokens=2000))

    assert (tools.score, tools.reasons) == (2, ["tools+2"])
    assert (fenced_code.score, fenced_code.reasons) == (2, ["code+2"])
    assert (max_tokens.score, max_tokens.reasons) == (1, ["long_output+1"])


def test_classifier_scans_only_last_user_message_and_handles_missing_content():
    decision = classify_request(
        {
            "messages": [
                {"role": "system", "content": "Prove the theorem."},
                {"role": "user", "content": "Analyze this carefully."},
                {"role": "assistant", "content": "Derive a proof."},
                {"role": "user", "content": None},
            ]
        }
    )
    parts = classify_request(
        {
            "messages": [
                {"role": "user", "content": None},
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": "ignored"}},
                        {"type": "text", "text": "What is 2+2?"},
                    ],
                },
            ]
        }
    )

    assert decision.score == 0
    assert parts.score == 0


def test_classifier_handles_100_kilobyte_prompt_quickly():
    started = time.perf_counter()
    decision = classify_request(_request("x" * 100_000))
    elapsed = time.perf_counter() - started

    assert decision.score == 3
    assert elapsed < 0.5
