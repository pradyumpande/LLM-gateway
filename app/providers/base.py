from abc import ABC, abstractmethod
from typing import Any

import httpx

from app.config import ProviderConfig


class ProviderError(Exception):
    def __init__(
        self,
        status_code: int,
        message: str,
        retryable: bool = False,
        *,
        kind: str = "http",
        retry_after_s: float | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code, self.message, self.retryable = (
            status_code,
            message,
            retryable,
        )
        self.kind = kind
        self.retry_after_s = retry_after_s


class BaseProvider(ABC):
    def __init__(
        self,
        name: str,
        cfg: ProviderConfig,
        api_key: str,
        client: httpx.AsyncClient,
    ) -> None:
        self.name = name
        self.cfg = cfg
        self.api_key = api_key
        self.client = client

    @abstractmethod
    async def chat(
        self,
        payload: dict[str, Any],
        model_id: str,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        raise NotImplementedError
