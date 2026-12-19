#!/usr/bin/env python3
"""Check the free cloud services before deploying; optionally create the schema.

    python scripts/check_cloud.py                  connectivity only
    python scripts/check_cloud.py --apply-schema   also create tables in Neon (idempotent)

Reads deploy/cloud.env. Prints PASS/FAIL per service and never prints secrets:
on failure only the exception class is shown, because messages can echo hosts
or credentials.
"""
import argparse
import asyncio
import pathlib
import sys

import httpx

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.db import clean_dsn  # noqa: E402

REQUIRED = ("NEON_URL", "UPSTASH_URL", "QDRANT_URL", "QDRANT_API_KEY", "GEMINI_API_KEY", "ADMIN_TOKEN")


def load(path: pathlib.Path) -> dict[str, str]:
    env = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            env[key.strip()] = value.strip().strip('"').strip("'")
    return env


async def check_neon(env: dict, apply: bool):
    import asyncpg

    conn = await asyncpg.connect(clean_dsn(env["NEON_URL"]), timeout=30)
    try:
        await conn.fetchval("SELECT 1")
        if apply:
            have = await conn.fetchval("SELECT to_regclass('public.teams') IS NOT NULL")
            if not have:
                await conn.execute((ROOT / "db/init/001_schema.sql").read_text(encoding="utf-8"))
            for name in ("002_day6.sql", "003_prompts.sql"):  # both idempotent
                await conn.execute((ROOT / "db/init" / name).read_text(encoding="utf-8"))
            # the local-only demo password must never allow a remote login
            await conn.execute("ALTER ROLE grafana_ro NOLOGIN")
        n = await conn.fetchval(
            "SELECT count(*) FROM information_schema.tables WHERE table_schema='public' "
            "AND table_name IN ('teams','api_keys','usage_logs','audit_log','prompts')"
        )
        hint = "" if n == 5 else " (run with --apply-schema)"
        return n == 5, f"{n}/5 tables{hint}"
    finally:
        await conn.close()


async def check_redis(env: dict):
    import redis.asyncio as redis

    r = redis.from_url(env["UPSTASH_URL"], decode_responses=True, socket_timeout=10, socket_connect_timeout=10)
    try:
        ok = await r.ping()
        now = await r.eval("return redis.call('TIME')[1]", 0)  # the rate limiter's Lua script needs EVAL + TIME
        return bool(ok) and bool(now), "PING ok, EVAL with TIME ok"
    finally:
        await r.aclose()


async def check_qdrant(env: dict):
    async with httpx.AsyncClient(timeout=15) as c:
        r = await c.get(env["QDRANT_URL"].rstrip("/") + "/collections", headers={"api-key": env["QDRANT_API_KEY"]})
        return r.status_code == 200, f"HTTP {r.status_code}"


async def check_gemini(env: dict):
    url = "https://generativelanguage.googleapis.com/v1beta/models/gemini-embedding-001:embedContent"
    async with httpx.AsyncClient(timeout=20) as c:
        r = await c.post(url, headers={"x-goog-api-key": env["GEMINI_API_KEY"]}, json={
            "model": "models/gemini-embedding-001",
            "content": {"parts": [{"text": "hello"}]},
            "outputDimensionality": 768,
        })
        n = len(r.json().get("embedding", {}).get("values", [])) if r.status_code == 200 else 0
        return n == 768, f"HTTP {r.status_code}, dims={n}"


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply-schema", action="store_true")
    ap.add_argument("--env-file", default=str(ROOT / "deploy" / "cloud.env"))
    args = ap.parse_args()
    path = pathlib.Path(args.env_file)
    if not path.exists():
        print(f"Missing {path}: copy deploy/cloud.env.example to it and fill it in.")
        return 2
    env = load(path)
    missing = [k for k in REQUIRED if not env.get(k)]
    if missing:
        print("MISSING in cloud.env:", ", ".join(missing))
        return 2
    results = []
    for name, coro in (
        ("Neon Postgres", check_neon(env, args.apply_schema)),
        ("Upstash Redis", check_redis(env)),
        ("Qdrant Cloud", check_qdrant(env)),
        ("Gemini embeddings", check_gemini(env)),
    ):
        try:
            ok, detail = await coro
        except Exception as exc:
            ok, detail = False, type(exc).__name__
        print(f"{'PASS' if ok else 'FAIL'}  {name:18} {detail}")
        results.append(ok)
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
