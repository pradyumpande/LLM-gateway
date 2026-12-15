#!/usr/bin/env python3
"""Print the total number of usage_logs rows (for before/after comparisons)."""
import asyncio, os
import asyncpg
from _env import load_env

load_env()


async def main():
    c = await asyncpg.connect(os.environ["DATABASE_URL"])
    print(await c.fetchval("SELECT count(*) FROM usage_logs"))
    await c.close()

asyncio.run(main())
