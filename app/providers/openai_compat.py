import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

import httpx

from app.config import ProviderConfig
from app.providers.base import BaseProvider, ProviderError


@dataclass
class StreamHandle:
    resp: httpx.Response
    lines: AsyncIterator[str]
    prefix: list[str] = field(default_factory=list)
    alias: str = ""


async def _read_prefix(lines: AsyncIterator[str]) -> list[str]:
    prefix: list[str] = []
    async for line in lines:
        prefix.append(line)
        if line.startswith("data:"):
            data = line[5:].strip()
            if data and data != "[DONE]":
                try:
                    obj = json.loads(data)
                except ValueError:
                    obj = None
                if isinstance(obj, dict) and "error" in obj and not obj.get(
                    "choices"
                ):
                    raise ProviderError(
                        502,
                        "provider sent an error event",
                        True,
                        kind="bad_response",
                    )
            return prefix
    raise ProviderError(
        502,
        "provider closed the stream without data",
        True,
        kind="bad_response",
    )


class OpenAICompatProvider(BaseProvider):
    def __init__(
        self,
        name: str,
        cfg: ProviderConfig,
        api_key: str,
        client: httpx.AsyncClient,
    ) -> None:
        super().__init__(name, cfg, api_key, client)
        self.url = cfg.base_url.rstrip("/") + "/chat/completions"
        self.headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }

    def _prepare(self, payload: dict[str, Any], model_id: str) -> dict[str, Any]:
        body = {
            key: value
            for key, value in payload.items()
            if key not in self.cfg.drop_params
        }
        body["model"] = model_id
        return body

    def _error_from_status(
        self,
        status: int,
        text: str,
        headers: httpx.Headers,
    ) -> ProviderError:
        try:
            retry_after = max(
                0.0,
                min(float(headers.get("retry-after")), 300.0),
            )
        except (TypeError, ValueError):
            retry_after = None

        try:
            payload = json.loads(text)
            error = payload["error"]
            message = error["message"]
        except (ValueError, KeyError, TypeError):
            message = text

        return ProviderError(
            status,
            str(message)[:500],
            status in (408, 429) or status >= 500,
            retry_after_s=retry_after,
        )

    async def chat(
        self,
        payload: dict[str, Any],
        model_id: str,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        body = self._prepare(payload, model_id)
        try:
            response = await self.client.post(
                self.url,
                json=body,
                headers=self.headers,
                timeout=httpx.Timeout(timeout or 30.0, connect=5.0),
            )
        except httpx.TimeoutException as exc:
            raise ProviderError(
                504,
                "provider timed out",
                True,
                kind="timeout",
            ) from exc
        except httpx.HTTPError as exc:
            raise ProviderError(
                502,
                "could not reach provider",
                True,
                kind="network",
            ) from exc

        if response.status_code >= 400:
            raise self._error_from_status(
                response.status_code,
                response.text,
                response.headers,
            )

        try:
            data = response.json()
        except ValueError:
            data = None
        if not (
            isinstance(data, dict)
            and isinstance(data.get("choices"), list)
            and data["choices"]
        ):
            raise ProviderError(
                502,
                "invalid response from provider",
                True,
                kind="bad_response",
            )
        return data

    async def open_stream(
        self,
        payload: dict[str, Any],
        model_id: str,
        timeout: float,
        first_chunk_timeout: float,
    ) -> StreamHandle:
        body = self._prepare(payload, model_id)
        body["stream"] = True
        if self.cfg.stream_usage:
            body["stream_options"] = {
                **(body.get("stream_options") or {}),
                "include_usage": True,
            }
        request = self.client.build_request(
            "POST",
            self.url,
            json=body,
            headers=self.headers,
            timeout=httpx.Timeout(timeout, connect=5.0),
        )
        try:
            response = await self.client.send(request, stream=True)
        except httpx.TimeoutException as exc:
            raise ProviderError(
                504,
                "provider timed out",
                True,
                kind="timeout",
            ) from exc
        except httpx.HTTPError as exc:
            raise ProviderError(
                502,
                "could not reach provider",
                True,
                kind="network",
            ) from exc

        if response.status_code >= 400:
            try:
                try:
                    text = (await response.aread())[:2000].decode(
                        "utf-8",
                        "replace",
                    )
                except httpx.TimeoutException as exc:
                    raise ProviderError(
                        504,
                        "provider timed out",
                        True,
                        kind="timeout",
                    ) from exc
                except httpx.HTTPError as exc:
                    raise ProviderError(
                        502,
                        "could not read provider error response",
                        True,
                        kind="network",
                    ) from exc
            finally:
                await response.aclose()
            raise self._error_from_status(
                response.status_code,
                text,
                response.headers,
            )

        lines = response.aiter_lines()
        try:
            prefix = await asyncio.wait_for(
                _read_prefix(lines),
                timeout=first_chunk_timeout,
            )
        except asyncio.TimeoutError as exc:
            await response.aclose()
            raise ProviderError(
                504,
                "no data from provider stream",
                True,
                kind="timeout",
            ) from exc
        except httpx.TimeoutException as exc:
            await response.aclose()
            raise ProviderError(
                504,
                "provider timed out",
                True,
                kind="timeout",
            ) from exc
        except httpx.HTTPError as exc:
            await response.aclose()
            raise ProviderError(
                502,
                "provider stream failed",
                True,
                kind="network",
            ) from exc
        except BaseException:
            await response.aclose()
            raise

        return StreamHandle(response, lines, prefix)
