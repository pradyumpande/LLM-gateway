import asyncio
import json

import httpx
import pytest

from app.config import ProviderConfig
from app.providers.base import ProviderError
from app.providers.openai_compat import OpenAICompatProvider
from app.router.errors import Action, Scope, classify_error


def _provider(handler, *, drop_params=None, stream_usage=True):
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = OpenAICompatProvider(
        name="test-provider",
        cfg=ProviderConfig(
            base_url="https://api.example.test/v1/",
            api_key_env="TEST_API_KEY",
            drop_params=drop_params or [],
            stream_usage=stream_usage,
        ),
        api_key="test-key",
        client=client,
    )
    return client, provider


def test_chat_sets_per_call_model_and_copies_and_filters_payload():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["authorization"] = request.headers["Authorization"]
        captured["content_type"] = request.headers["Content-Type"]
        captured["timeout"] = request.extensions["timeout"]
        captured["payload"] = json.loads(request.content)
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    async def run() -> None:
        client, provider = _provider(handler, drop_params=["unsupported"])
        try:
            payload = {
                "model": "public-alias",
                "messages": [{"role": "user", "content": "hi"}],
                "unsupported": True,
            }
            response = await provider.chat(payload, "provider-model", timeout=12)

            assert response["choices"]
            assert provider.name == "test-provider"
            assert provider.url == "https://api.example.test/v1/chat/completions"
            assert captured["url"] == provider.url
            assert captured["authorization"] == "Bearer test-key"
            assert captured["content_type"] == "application/json"
            assert captured["timeout"]["read"] == 12
            assert captured["payload"] == {
                "model": "provider-model",
                "messages": [{"role": "user", "content": "hi"}],
            }
            assert payload["model"] == "public-alias"
            assert payload["unsupported"] is True
        finally:
            await client.aclose()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("retry_after", "expected"),
    [("7", 7.0), ("Sun, 06 Nov 1994 08:49:37 GMT", None)],
)
def test_http_error_parses_only_numeric_retry_after(retry_after, expected):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, headers={"Retry-After": retry_after})

    async def run() -> None:
        client, provider = _provider(handler)
        try:
            with pytest.raises(ProviderError) as exc_info:
                await provider.chat({}, "test-model")
            assert exc_info.value.retry_after_s == expected
        finally:
            await client.aclose()

    asyncio.run(run())


def test_open_stream_copies_payload_and_returns_first_data_prefix():
    captured = {}

    class EventStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b": keepalive\n\n"
            yield b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'
            yield b"data: [DONE]\n\n"

        async def aclose(self):
            return None

    def handler(request: httpx.Request) -> httpx.Response:
        captured["payload"] = json.loads(request.content)
        return httpx.Response(200, stream=EventStream())

    async def run() -> None:
        client, provider = _provider(handler)
        try:
            payload = {
                "model": "public-alias",
                "messages": [],
                "stream_options": {"include_usage": False, "custom": True},
            }
            handle = await provider.open_stream(
                payload,
                "provider-model",
                timeout=8,
                first_chunk_timeout=1,
            )

            remaining = [line async for line in handle.lines]
            assert handle.prefix + remaining == [
                ": keepalive",
                "",
                'data: {"choices":[{"delta":{"content":"hi"}}]}',
                "",
                "data: [DONE]",
                "",
            ]
            assert captured["payload"] == {
                "model": "provider-model",
                "messages": [],
                "stream": True,
                "stream_options": {"include_usage": True, "custom": True},
            }
            assert payload["model"] == "public-alias"
            assert payload["stream_options"]["include_usage"] is False
            await handle.resp.aclose()
        finally:
            await client.aclose()

    asyncio.run(run())


def test_open_stream_can_disable_usage_chunk():
    captured = {}

    class EventStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'

        async def aclose(self):
            return None

    def handler(request: httpx.Request) -> httpx.Response:
        captured["payload"] = json.loads(request.content)
        return httpx.Response(200, stream=EventStream())

    async def run() -> None:
        client, provider = _provider(handler, stream_usage=False)
        try:
            handle = await provider.open_stream({}, "provider-model", 8, 1)
            assert "stream_options" not in captured["payload"]
            await handle.resp.aclose()
        finally:
            await client.aclose()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("stream", "expected_kind", "message"),
    [
        (
            b'data: {"error":{"message":"bad"},"choices":[]}\n\n',
            "bad_response",
            "provider sent an error event",
        ),
        (
            b": comment\n\n",
            "bad_response",
            "provider closed the stream without data",
        ),
    ],
)
def test_open_stream_rejects_error_or_missing_data(stream, expected_kind, message):
    class EventStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield stream

        async def aclose(self):
            return None

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=EventStream())

    async def run() -> None:
        client, provider = _provider(handler)
        try:
            with pytest.raises(ProviderError) as exc_info:
                await provider.open_stream({}, "provider-model", 8, 1)
            assert exc_info.value.status_code == 502
            assert exc_info.value.kind == expected_kind
            assert exc_info.value.message == message
        finally:
            await client.aclose()

    asyncio.run(run())


def test_open_stream_maps_http_errors_and_first_chunk_timeout():
    def status_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            503,
            json={"error": {"message": "provider unavailable"}},
        )

    class NeverStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            await asyncio.Event().wait()
            yield b'data: {"choices":[]}\n\n'

        async def aclose(self):
            return None

    def timeout_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=NeverStream())

    class BrokenErrorBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b""
            raise httpx.ReadError("broken error body")

        async def aclose(self):
            return None

    def broken_error_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, stream=BrokenErrorBody())

    async def run() -> None:
        client, provider = _provider(status_handler)
        try:
            with pytest.raises(ProviderError) as status_error:
                await provider.open_stream({}, "model", 8, 1)
            assert status_error.value.status_code == 503
            assert status_error.value.message == "provider unavailable"
        finally:
            await client.aclose()

        client, provider = _provider(broken_error_handler)
        try:
            with pytest.raises(ProviderError) as body_error:
                await provider.open_stream({}, "model", 8, 1)
            assert body_error.value.status_code == 502
            assert body_error.value.kind == "network"
        finally:
            await client.aclose()

        client, provider = _provider(timeout_handler)
        try:
            with pytest.raises(ProviderError) as timeout_error:
                await provider.open_stream({}, "model", 8, 0)
            assert timeout_error.value.status_code == 504
            assert timeout_error.value.kind == "timeout"
        finally:
            await client.aclose()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("status_code", "retryable"),
    [
        (400, False),
        (401, False),
        (404, False),
        (429, True),
        (500, True),
        (503, True),
    ],
)
def test_chat_maps_http_errors_and_retry_after(status_code, retryable):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status_code,
            headers={"Retry-After": "301"},
            json={"error": {"message": "provider failure"}},
        )

    async def run() -> None:
        client, provider = _provider(handler)
        try:
            with pytest.raises(ProviderError) as exc_info:
                await provider.chat({"messages": []}, "test-model")

            error = exc_info.value
            assert error.status_code == status_code
            assert error.message == "provider failure"
            assert error.retryable is retryable
            assert error.kind == "http"
            assert error.retry_after_s == 300
        finally:
            await client.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("retry_after", ["not-a-number", "Sun, 06 Nov 1994 08:49:37 GMT"])
def test_http_error_ignores_invalid_retry_after(retry_after):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            headers={"Retry-After": retry_after},
            text="upstream overloaded",
        )

    async def run() -> None:
        client, provider = _provider(handler)
        try:
            with pytest.raises(ProviderError) as exc_info:
                await provider.chat({}, "test-model")
            assert exc_info.value.message == "upstream overloaded"
            assert exc_info.value.retry_after_s is None
        finally:
            await client.aclose()

    asyncio.run(run())


def test_chat_maps_timeout_to_timeout_kind():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out")

    async def run() -> None:
        client, provider = _provider(handler)
        try:
            with pytest.raises(ProviderError) as exc_info:
                await provider.chat({}, "test-model")
            assert exc_info.value.status_code == 504
            assert exc_info.value.retryable is True
            assert exc_info.value.kind == "timeout"
        finally:
            await client.aclose()

    asyncio.run(run())


def test_chat_maps_connection_error_to_network_kind():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection failed", request=request)

    async def run() -> None:
        client, provider = _provider(handler)
        try:
            with pytest.raises(ProviderError) as exc_info:
                await provider.chat({}, "test-model")
            assert exc_info.value.status_code == 502
            assert exc_info.value.message == "could not reach provider"
            assert exc_info.value.retryable is True
            assert exc_info.value.kind == "network"
        finally:
            await client.aclose()

    asyncio.run(run())


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, text="not json"),
        httpx.Response(200, json={"choices": []}),
        httpx.Response(200, json=[]),
    ],
)
def test_chat_rejects_bad_success_responses(response):
    def handler(request: httpx.Request) -> httpx.Response:
        return response

    async def run() -> None:
        client, provider = _provider(handler)
        try:
            with pytest.raises(ProviderError) as exc_info:
                await provider.chat({}, "test-model")
            assert exc_info.value.status_code == 502
            assert exc_info.value.retryable is True
            assert exc_info.value.kind == "bad_response"
        finally:
            await client.aclose()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (ProviderError(504, "timeout", True, kind="timeout"), (Action.FALLBACK, Scope.PROVIDER)),
        (ProviderError(502, "network", True, kind="network"), (Action.RETRY_SAME, Scope.PROVIDER)),
        (ProviderError(502, "bad body", True, kind="bad_response"), (Action.RETRY_SAME, Scope.PROVIDER)),
        (ProviderError(429, "limited", True), (Action.FALLBACK, Scope.MODEL)),
        (ProviderError(404, "missing", False), (Action.FALLBACK, Scope.MODEL)),
        (ProviderError(401, "unauthorized"), (Action.FALLBACK, Scope.PROVIDER)),
        (ProviderError(503, "unavailable", True), (Action.RETRY_SAME, Scope.PROVIDER)),
        (ProviderError(501, "not implemented", True), (Action.FALLBACK, Scope.PROVIDER)),
        (ProviderError(400, "bad request"), (Action.FATAL, Scope.NONE)),
    ],
)
def test_classify_provider_errors(error, expected):
    assert classify_error(error) == expected
