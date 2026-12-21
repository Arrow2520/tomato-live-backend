"""Reusable Redis rider location and presence service.

Key conventions:
- `riders:geo`: Redis GEO sorted set storing rider UUIDs in (lng, lat, member) order.
- `rider:{id}:online`: String presence marker expiring after RIDER_OFFLINE_TIMEOUT_SECONDS.
- `rider:{id}:location`: Hash with latest lat, lng, and server UTC last_seen timestamp;
  retained for LOCATION_RETENTION_SECONDS (24 hours) for diagnostics and recovery.
"""

from collections.abc import Sequence
from datetime import UTC, datetime
from uuid import UUID

from redis.asyncio import Redis

RIDERS_GEO_KEY = "riders:geo"
LOCATION_RETENTION_SECONDS = 86_400  # 24 hours


def rider_online_key(rider_id: UUID) -> str:
    """Return the expiring Redis presence key for a rider."""
    return f"rider:{rider_id}:online"


def rider_location_key(rider_id: UUID) -> str:
    """Return the Redis hash key holding a rider's latest coordinates and timestamp."""
    return f"rider:{rider_id}:location"


async def seed_rider_locations(
    redis_client: Redis,
    locations: Sequence[tuple[UUID, float, float]],
    *,
    offline_timeout_seconds: int,
) -> None:
    """Batch-seed rider coordinates and online presence into Redis via pipeline.

    Each element in `locations` is `(rider_id, lat, lng)`. Coordinates are converted
    to Redis GEO's `(lng, lat, member)` order internally.
    """
    if not locations:
        return

    last_seen = datetime.now(tz=UTC).isoformat()
    # Flat sequence required by redis-py geoadd: (lng1, lat1, member1, ...)
    geo_values: list[float | str] = []
    for rider_id, lat, lng in locations:
        geo_values.extend((lng, lat, str(rider_id)))

    async with redis_client.pipeline(transaction=True) as pipe:
        pipe.geoadd(RIDERS_GEO_KEY, geo_values)
        for rider_id, lat, lng in locations:
            pipe.set(rider_online_key(rider_id), "1", ex=offline_timeout_seconds)
            loc_key = rider_location_key(rider_id)
            pipe.hset(
                loc_key,
                mapping={
                    "lat": str(lat),
                    "lng": str(lng),
                    "last_seen": last_seen,
                },
            )
            pipe.expire(loc_key, LOCATION_RETENTION_SECONDS)
        await pipe.execute()


async def remove_rider_locations(
    redis_client: Redis,
    rider_ids: Sequence[UUID],
) -> None:
    """Best-effort removal of seeded rider location and presence keys."""
    if not rider_ids:
        return

    members = [str(rider_id) for rider_id in rider_ids]
    keys_to_delete: list[str] = []
    for rider_id in rider_ids:
        keys_to_delete.append(rider_online_key(rider_id))
        keys_to_delete.append(rider_location_key(rider_id))

    async with redis_client.pipeline(transaction=True) as pipe:
        pipe.zrem(RIDERS_GEO_KEY, *members)
        pipe.delete(*keys_to_delete)
        await pipe.execute()
