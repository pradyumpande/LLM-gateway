import asyncio
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from app.auth import AuthContext
from app.providers.openai_compat import StreamHandle
from app.router.breaker import BreakerRegistry
from app.router.streaming import sse_body


class TrackingStream(httpx.AsyncByteStream):
    def __init__(self) -> None:
        self.closed = False

    async def __aiter__(self):
        if False:
            yield b""

    async def aclose(self) -> None:
        self.closed = True


def _app():
    breakers = BreakerRegistry(["provider-a"])
    app = SimpleNamespace(
        state=SimpleNamespace(
            router=SimpleNamespace(breakers=breakers),
            bg_tasks=set(),
            redis=object(),
            db=object(),
        )
    )
    return app, breakers.get("provider-a")


def _context() -> AuthContext:
    return AuthContext(
        team_id=1,
        key_id=1,
        team_name="stream-test",
        rpm=60,
        burst=10,
        budget_usd=Decimal("10"),
        pii_action="mask",
    )


@pytest.mark.asyncio
async def test_midstream_failure_emits_error_and_done_and_records_failure(
    monkeypatch,
):
    app, breaker = _app()
    st = SimpleNamespace()
    stream = TrackingStream()
    response = httpx.Response(200, stream=stream)
    cost = Mock(return_value=Decimal("0.01"))
    spend = AsyncMock()
    monkeypatch.setattr("app.router.streaming.cost_usd", cost)
    monkeypatch.setattr("app.router.streaming.record_spend", spend)

    async def lines():
        yield ""
        raise RuntimeError("injected upstream failure")

    handle = StreamHandle(
        response,
        lines=lines(),
        prefix=[
            'data: {"choices":[{"delta":{"content":"one "}}]}',
        ],
        alias="model-a",
    )
    output = [
        chunk
        async for chunk in sse_body(
            app,
            handle,
            "model-a",
            "provider-a",
            {"messages": [{"role": "user", "content": "hello"}]},
            _context(),
            "2026-11",
            st,
        )
    ]
    await asyncio.gather(*tuple(app.state.bg_tasks))

    assert any("one " in chunk for chunk in output)
    assert any("upstream stream interrupted" in chunk for chunk in output)
    assert output[-1] == "data: [DONE]\n\n"
    assert breaker.stats["failure"] == 1
    assert stream.closed
    cost.assert_called_once_with("model-a", 1, 1)
    assert st.error_code == "stream_interrupted"
    assert (st.prompt_tokens, st.completion_tokens) == (1, 1)
    assert st.cost_usd == Decimal("0.01")
    assert st.usage_estimated is True
    spend.assert_awaited_once_with(
        app.state.redis,
        app.state.db,
        _context(),
        "2026-11",
        Decimal("0.01"),
    )


@pytest.mark.asyncio
async def test_client_cancellation_does_not_count_as_provider_failure(monkeypatch):
    app, breaker = _app()
    st = SimpleNamespace()
    stream = TrackingStream()
    response = httpx.Response(200, stream=stream)
    spend = AsyncMock()
    monkeypatch.setattr(
        "app.router.streaming.cost_usd",
        lambda alias, prompt, completion: Decimal("0.002"),
    )
    monkeypatch.setattr("app.router.streaming.record_spend", spend)
    first_chunk = asyncio.Event()

    async def lines():
        await asyncio.Event().wait()
        yield ""

    handle = StreamHandle(
        response,
        lines=lines(),
        prefix=[
            'data: {"choices":[{"delta":{"content":"partial"}}]}',
        ],
    )

    async def consume():
        async for _ in sse_body(
            app,
            handle,
            "model-a",
            "provider-a",
            {"messages": [{"role": "user", "content": "hello world"}]},
            _context(),
            "2026-11",
            st,
        ):
            first_chunk.set()

    task = asyncio.create_task(consume())
    await first_chunk.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.gather(*tuple(app.state.bg_tasks))

    assert breaker.stats["failure"] == 0
    assert stream.closed
    spend.assert_awaited_once()
    assert not hasattr(st, "error_code")
    assert st.cost_usd == Decimal("0.002")  # partial stream is still billed
