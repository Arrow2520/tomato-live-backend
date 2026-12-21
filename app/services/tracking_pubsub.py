"""Redis Pub/Sub publisher and SSE formatting helpers for order tracking.

Notifications are best-effort signals prompting connected SSE consumers to refresh
their trusted snapshot from PostgreSQL and Redis. They are never authoritative state
and must only be published AFTER the corresponding database transaction commits.
"""

import json
import logging
from collections.abc import Sequence
from uuid import UUID

from redis.asyncio import Redis
from redis.exceptions import RedisError

logger = logging.getLogger(__name__)


def order_tracking_channel(order_id: UUID) -> str:
    """Return the per-order Redis Pub/Sub channel name."""
    return f"order:{order_id}:tracking"


def format_sse_event(event: str, data: str) -> str:
    """Serialize one Server-Sent Events message frame."""
    return f"event: {event}\ndata: {data}\n\n"


def format_sse_heartbeat() -> str:
    """Serialize an SSE comment heartbeat frame."""
    return ": heartbeat\n\n"


async def publish_order_event(
    redis_client: Redis | None,
    order_id: UUID,
    event_type: str,
) -> bool:
    """Publish a post-commit tracking notification signal for a single order.

    Failures are logged and swallowed so committed database transactions are never
    reported as failed solely because Pub/Sub delivery had a transient error.
    """
    if redis_client is None:
        return False

    channel = order_tracking_channel(order_id)
    payload = json.dumps({"event": event_type, "order_id": str(order_id)}, separators=(",", ":"))
    try:
        await redis_client.publish(channel, payload)
        return True
    except (RedisError, OSError) as exc:
        logger.warning(
            "Failed to publish order tracking notification",
            extra={
                "order_id": str(order_id),
                "event_type": event_type,
                "error": type(exc).__name__,
            },
        )
        return False


async def publish_rider_location_events(
    redis_client: Redis | None,
    order_ids: Sequence[UUID],
) -> int:
    """Publish location_update signals for each active order assigned to a rider."""
    if redis_client is None or not order_ids:
        return 0

    try:
        async with redis_client.pipeline(transaction=False) as pipe:
            for order_id in order_ids:
                payload = json.dumps(
                    {"event": "location_update", "order_id": str(order_id)},
                    separators=(",", ":"),
                )
                pipe.publish(order_tracking_channel(order_id), payload)
            await pipe.execute()
        return len(order_ids)
    except (RedisError, OSError) as exc:
        logger.warning(
            "Failed to publish rider location tracking notifications",
            extra={"order_count": len(order_ids), "error": type(exc).__name__},
        )
        return 0
