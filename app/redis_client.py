"""Asynchronous Redis client lifecycle and health checking."""

import asyncio
import logging

from fastapi import FastAPI, Request
from redis.asyncio import ConnectionPool, Redis

from app.config import Settings

logger = logging.getLogger(__name__)

HEALTHCHECK_TIMEOUT_SECONDS = 3.0


def create_redis_resources(redis_url: str) -> tuple[ConnectionPool, Redis]:
    """Create a reusable async Redis connection pool and client."""
    pool = ConnectionPool.from_url(
        redis_url,
        decode_responses=True,
        socket_connect_timeout=3,
        socket_timeout=3,
        health_check_interval=30,
    )
    client = Redis(connection_pool=pool)
    return pool, client


def init_redis(app: FastAPI, settings: Settings) -> None:
    """Attach the async Redis pool and client to application state."""
    pool, client = create_redis_resources(settings.redis_url)
    app.state.redis_pool = pool
    app.state.redis_client = client


async def close_redis(app: FastAPI) -> None:
    """Close Redis client and connection pool gracefully during shutdown."""
    client: Redis | None = getattr(app.state, "redis_client", None)
    pool: ConnectionPool | None = getattr(app.state, "redis_pool", None)
    if client is not None:
        await client.aclose()
    if pool is not None:
        await pool.disconnect()


def get_redis(request: Request) -> Redis:
    """Return the shared async Redis client from application state."""
    client: Redis = request.app.state.redis_client
    return client


async def check_redis_health(client: Redis) -> tuple[bool, str | None]:
    """Verify Redis connectivity with a bounded PING probe."""
    try:
        result = await asyncio.wait_for(client.ping(), timeout=HEALTHCHECK_TIMEOUT_SECONDS)
        if result is not True:
            return False, "unexpected_response"
        return True, None
    except Exception as exc:
        logger.warning("Redis readiness check failed", extra={"error": type(exc).__name__})
        return False, "unreachable"
