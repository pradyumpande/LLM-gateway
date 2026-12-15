import asyncio
import math
import time
from pathlib import Path
from typing import Any

import httpx


class EmbedderUnavailableError(RuntimeError):
    pass


class FastEmbedEmbedder:
    def __init__(self, model_name: str, cache_dir: str | Path) -> None:
        try:
            from fastembed import TextEmbedding
        except ImportError as exc:
            raise EmbedderUnavailableError(
                "FastEmbed is required for semantic cache embeddings."
            ) from exc

        self.name = model_name
        self._model: Any = TextEmbedding(
            model_name=model_name,
            cache_dir=str(cache_dir),
        )
        self.dim = len(self.embed_sync("warm up"))
        self._sem = asyncio.Semaphore(2)

    def embed_sync(self, text: str) -> list[float]:
        vector = next(iter(self._model.embed([text])))
        if hasattr(vector, "tolist"):
            return [float(value) for value in vector.tolist()]
        return [float(value) for value in vector]

    async def embed(self, text: str) -> list[float]:
        async with self._sem:
            return await asyncio.to_thread(self.embed_sync, text)


class GeminiEmbedder:
    URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:embedContent"

    def __init__(self, api_key: str, model: str = "gemini-embedding-001", dim: int = 768, timeout_s: float = 8.0):
        if not api_key:
            raise RuntimeError("GEMINI_API_KEY is required for EMBED_BACKEND=gemini")
        self.model, self.dim, self.timeout_s = model, dim, timeout_s
        self.name = f"{model}-{dim}"                   # part of the Qdrant collection name
        self._url = self.URL.format(model=model)
        self._headers = {"x-goog-api-key": api_key, "Content-Type": "application/json"}   # header, never ?key= (URLs get logged)
        self._client: httpx.AsyncClient | None = None

    def _body(self, text: str) -> dict:
        return {"model": f"models/{self.model}", "content": {"parts": [{"text": text}]},
                "taskType": "SEMANTIC_SIMILARITY", "outputDimensionality": self.dim}

    def _parse(self, data: dict) -> list[float]:
        vec = data["embedding"]["values"]
        if len(vec) != self.dim:
            raise RuntimeError(f"expected {self.dim} dims, got {len(vec)}")
        norm = math.sqrt(sum(x * x for x in vec)) or 1.0       # reduced dimensions are not unit length
        return [x / norm for x in vec]

    async def embed(self, text: str) -> list[float]:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self.timeout_s)
        r = await self._client.post(self._url, headers=self._headers, json=self._body(text))
        r.raise_for_status()
        return self._parse(r.json())

    def embed_sync(self, text: str, retries: int = 4) -> list[float]:      # used by the tuning script
        delay = 1.0
        for attempt in range(retries):
            r = httpx.post(self._url, headers=self._headers, json=self._body(text), timeout=self.timeout_s)
            if r.status_code == 429 and attempt < retries - 1:
                time.sleep(delay)
                delay *= 2
                continue
            r.raise_for_status()
            return self._parse(r.json())

    async def aclose(self):
        if self._client:
            await self._client.aclose()
