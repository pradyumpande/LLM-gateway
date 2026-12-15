"""PromptStore: ref parsing and the 30 s in-process cache (no database)."""

import asyncio

import pytest

from app.prompts import InvalidPromptRef, Prompt, PromptStore, parse_ref


class FakeDB:
    def __init__(self, rows=None, error=None):
        self.rows = rows or {}  # (name, version) -> text
        self.error = error
        self.queries = 0

    async def fetchrow(self, query, name, *version):
        self.queries += 1
        if self.error:
            raise self.error
        found = [v for n, v in self.rows if n == name and (not version or v == version[0])]
        return {"version": max(found), "text": self.rows[(name, max(found))]} if found else None


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def run(coro):
    return asyncio.run(coro)


@pytest.mark.parametrize("ref, expected", [
    ("support", ("support", None)),
    ("support@v2", ("support", 2)),
    ("team.faq-bot_3@v10", ("team.faq-bot_3", 10)),
])
def test_parse_valid_refs(ref, expected):
    assert parse_ref(ref) == expected


@pytest.mark.parametrize("ref", ["", "support@2", "support@v0", "support@v", "@v1", "a b", "x" * 101, 3, None])
def test_parse_rejects_malformed_refs(ref):
    with pytest.raises(InvalidPromptRef):
        parse_ref(ref)


def test_resolves_latest_and_fixed_versions():
    store = PromptStore(FakeDB({("support", 1): "one", ("support", 2): "two"}))
    assert run(store.resolve("support")) == Prompt("support", 2, "two")
    assert run(store.resolve("support@v1")).ref == "support@v1"
    assert run(store.resolve("missing")) is None


def test_lookups_are_cached_for_30_seconds_including_misses():
    db, clock = FakeDB({("support", 1): "one"}), Clock()
    store = PromptStore(db, clock=clock)
    for _ in range(3):
        run(store.resolve("support"))
        run(store.resolve("missing"))
    assert db.queries == 2
    clock.now = 30.1
    run(store.resolve("support"))
    assert db.queries == 3


def test_forget_drops_every_cached_version_of_a_name():
    db = FakeDB({("support", 1): "one"})
    store = PromptStore(db)
    run(store.resolve("support"))
    run(store.resolve("support@v1"))
    db.rows[("support", 2)] = "two"
    store.forget("support")
    assert run(store.resolve("support")).version == 2


def test_cache_size_is_bounded():
    store = PromptStore(FakeDB(), max_entries=10)
    for i in range(50):
        run(store.resolve(f"name{i}"))
    assert len(store._cache) == 10


def test_database_errors_propagate_and_are_not_cached():
    db = FakeDB(error=ConnectionRefusedError("db down"))
    store = PromptStore(db)
    with pytest.raises(ConnectionRefusedError):
        run(store.resolve("support"))
    db.error, db.rows = None, {("support", 1): "one"}
    assert run(store.resolve("support")).version == 1
