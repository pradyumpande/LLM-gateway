import redis.asyncio as redis


def create_client(url: str) -> redis.Redis:
    # Timeouts: a hung Redis must fail fast
    # instead of hanging every request.
    return redis.from_url(
        url,
        decode_responses=True,
        socket_timeout=2,
        socket_connect_timeout=2,
        health_check_interval=30,
    )