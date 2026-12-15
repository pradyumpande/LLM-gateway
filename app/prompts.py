"""Versioned system prompts.

Clients send ``"prompt": "support@v2"`` (a fixed version) or ``"prompt": "support"``
(the latest). The gateway looks it up, prepends it as a system message and
records ``support@v2`` in the usage log.

Versions are immutable: a new text is a new version (``POST /admin/prompts``).
Lookups are cached in-process for 30 s, so "latest" can lag a new version by up
to 30 s in other worker processes (this process forgets the name on create).
"""

import re
import time
from dataclasses import dataclass

from app.db import bounded

NAME_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$"
_REF = re.compile(r"^(?P<name>[A-Za-z0-9][A-Za-z0-9._-]{0,99})(?:@v(?P<version>[1-9][0-9]{0,8}))?$")
MAX_TEXT_CHARS = 20_000
_LOOKUP_TIMEOUT_S = 5.0


class InvalidPromptRef(ValueError):
    pass


@dataclass(frozen=True)
class Prompt:
    name: str
    version: int
    text: str

    @property
    def ref(self) -> str:
        return f"{self.name}@v{self.version}"


def parse_ref(ref: object) -> tuple[str, int | None]:
    """'support@v2' -> ('support', 2); 'support' -> ('support', None)."""
    match = _REF.match(ref) if isinstance(ref, str) else None
    if match is None:
        raise InvalidPromptRef(
            "'prompt' must be a prompt name, optionally with a version: "
            "'name' or 'name@v2'."
        )
    version = match["version"]
    return match["name"], int(version) if version else None


class PromptStore:
    def __init__(self, db, *, ttl_s: float = 30.0, max_entries: int = 1024, clock=time.monotonic):
        self.db = db
        self.ttl_s = ttl_s
        self.max_entries = max_entries
        self.clock = clock
        # (name, version or None) -> (expires_at, Prompt or None). Misses are
        # cached too, so a flood of unknown names does not reach the database.
        self._cache: dict[tuple[str, int | None], tuple[float, Prompt | None]] = {}

    async def resolve(self, ref: object) -> Prompt | None:
        """The prompt for ``ref``, or None if it does not exist.

        Raises InvalidPromptRef for a malformed ref and app.db.DB_UNAVAILABLE
        errors when the database cannot be reached.
        """
        key = parse_ref(ref)
        now = self.clock()
        hit = self._cache.get(key)
        if hit is not None and hit[0] > now:
            return hit[1]
        prompt = await bounded(self._fetch(*key), _LOOKUP_TIMEOUT_S)
        self._remember(key, prompt, now)
        return prompt

    def forget(self, name: str) -> None:
        for key in [k for k in self._cache if k[0] == name]:
            del self._cache[key]

    async def _fetch(self, name: str, version: int | None) -> Prompt | None:
        if version is None:
            row = await self.db.fetchrow(
                "SELECT version, text FROM prompts WHERE name = $1 ORDER BY version DESC LIMIT 1",
                name,
            )
        else:
            row = await self.db.fetchrow(
                "SELECT version, text FROM prompts WHERE name = $1 AND version = $2",
                name,
                version,
            )
        return Prompt(name, row["version"], row["text"]) if row else None

    def _remember(self, key, prompt: Prompt | None, now: float) -> None:
        if len(self._cache) >= self.max_entries:
            for k in [k for k, (exp, _) in self._cache.items() if exp <= now]:
                del self._cache[k]
            while len(self._cache) >= self.max_entries:  # still full: drop the oldest
                del self._cache[next(iter(self._cache))]
        self._cache[key] = (now + self.ttl_s, prompt)
