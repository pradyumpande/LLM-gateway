import asyncpg


async def create_pool(dsn: str, *, max_size: int = 10, **kwargs) -> asyncpg.Pool:
    return await asyncpg.create_pool(dsn, min_size=1, max_size=max_size, **kwargs)


async def create_log_pool(dsn: str, max_size: int) -> asyncpg.Pool:
    """Small pool used only by background writers, so a slow log insert can
    never starve the request path (auth, budget) of connections."""
    return await create_pool(dsn, max_size=max_size, command_timeout=20)
