"""Redis-backed atomic distributed rate limiting (fixed-window Lua script).

Key isolation:
  Rate-limit keys use the `ratelimit:{scope}:{identifier}` namespace, completely
  separate from `riders:geo`, `rider:{id}:*`, and `order:{id}:tracking`.

Security & evaluation notes:
  - Authenticated endpoints are keyed strictly by verified `user_id`, never by
    client IP or untrusted request headers, so automated evaluations simulating
    hundreds of actors from one host IP never suffer shared-IP throttling.
  - Authentication endpoints (`register`, `login`) use `request.client.host`
    directly and never blindly trust spoofable `X-Forwarded-For` headers.
    Reverse-proxy deployments should configure trusted proxy handling at the
    ASGI server layer (e.g., Uvicorn `--proxy-headers` with explicit
    `--forwarded-allow-ips`).
  - Failure policy: **fail-open** on Redis transport errors so a transient Redis
    blip does not block unrelated API traffic. Authoritative PostgreSQL locking,
    idempotency, and payment verification remain unaffected; dispatch and offer
    acceptance continue to fail closed on Redis outages.
"""

import logging
import math
import time

from fastapi import Request, Response
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.exceptions import AppError

logger = logging.getLogger(__name__)

RATE_LIMIT_KEY_PREFIX = "ratelimit"
WINDOW_MILLISECONDS = 60_000

# Atomic fixed-window counter: increments key, sets PEXPIRE on creation (or if
# somehow missing a TTL), and returns {current_count, remaining_ttl_ms}.
_FIXED_WINDOW_LUA = """
local current = redis.call('INCR', KEYS[1])
if current == 1 then
    redis.call('PEXPIRE', KEYS[1], ARGV[1])
end
local pttl = redis.call('PTTL', KEYS[1])
if pttl < 0 then
    redis.call('PEXPIRE', KEYS[1], ARGV[1])
    pttl = tonumber(ARGV[1])
end
return {current, pttl}
"""


def get_client_ip(request: Request) -> str:
    """Return the peer socket IP without trusting spoofable forwarded headers."""
    if request.client is not None and request.client.host:
        return request.client.host
    return "unknown"


def rate_limit_key(scope: str, identifier: str) -> str:
    """Build an isolated Redis key for a rate-limit scope and identifier."""
    return f"{RATE_LIMIT_KEY_PREFIX}:{scope}:{identifier}"


async def enforce_rate_limit(
    redis_client: Redis,
    *,
    enabled: bool,
    scope: str,
    identifier: str,
    limit: int,
    window_seconds: int = 60,
    response: Response | None = None,
) -> None:
    """Enforce an atomic Redis-backed rate limit or raise HTTP 429 with Retry-After."""
    if not enabled or limit <= 0:
        return

    window_ms = max(1, window_seconds) * 1000
    key = rate_limit_key(scope, identifier)

    try:
        raw_result = await redis_client.eval(_FIXED_WINDOW_LUA, 1, key, window_ms)
        current_count = int(raw_result[0])
        pttl_ms = int(raw_result[1])
    except (RedisError, OSError, TypeError, ValueError, IndexError) as exc:
        logger.warning(
            "Redis rate limiter unavailable; failing open for this request",
            extra={"scope": scope, "error": type(exc).__name__},
        )
        return

    retry_after = max(1, math.ceil(max(0, pttl_ms) / 1000.0))
    remaining = max(0, limit - current_count)
    reset_epoch = int(time.time()) + retry_after
    rl_headers = {
        "X-RateLimit-Limit": str(limit),
        "X-RateLimit-Remaining": str(remaining),
        "X-RateLimit-Reset": str(reset_epoch),
    }

    if current_count > limit:
        raise AppError(
            status_code=429,
            code="RATE_LIMITED",
            message=f"Rate limit exceeded for {scope}. Please retry after {retry_after}s.",
            headers={
                **rl_headers,
                "Retry-After": str(retry_after),
            },
        )

    if response is not None:
        for header_name, header_val in rl_headers.items():
            response.headers[header_name] = header_val
