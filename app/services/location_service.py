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


async def update_rider_location(
    redis_client: Redis,
    rider_id: UUID,
    lat: float,
    lng: float,
    *,
    offline_timeout_seconds: int,
) -> datetime:
    """Atomically update a rider's GEO coordinate, latest location hash, and presence TTL.

    Uses a server-generated UTC timestamp. Safe extension point for Phase 5 SSE publishing.
    """
    last_seen = datetime.now(tz=UTC)
    loc_key = rider_location_key(rider_id)

    async with redis_client.pipeline(transaction=True) as pipe:
        # Redis GEO requires (longitude, latitude, member) order.
        pipe.geoadd(RIDERS_GEO_KEY, (lng, lat, str(rider_id)))
        pipe.set(rider_online_key(rider_id), "1", ex=offline_timeout_seconds)
        pipe.hset(
            loc_key,
            mapping={
                "lat": str(lat),
                "lng": str(lng),
                "last_seen": last_seen.isoformat(),
            },
        )
        pipe.expire(loc_key, LOCATION_RETENTION_SECONDS)
        await pipe.execute()

    return last_seen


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


async def is_rider_online(redis_client: Redis, rider_id: UUID) -> bool:
    """Check whether a rider currently holds a valid non-expired online presence key."""
    return bool(await redis_client.exists(rider_online_key(rider_id)))


async def find_nearby_online_riders(
    redis_client: Redis,
    *,
    lat: float,
    lng: float,
    radius_km: float,
) -> list[tuple[UUID, float]]:
    """Return all online riders within `radius_km`, ordered deterministically by distance.

    Does not apply an arbitrary result cap so unavailable closer riders never hide
    eligible riders further inside the search radius. Presence is verified via a single
    batched MGET call. Stale GEO entries are intentionally left untouched to avoid
    deleting a concurrently refreshed rider.
    """
    raw_results = await redis_client.geosearch(
        RIDERS_GEO_KEY,
        longitude=lng,
        latitude=lat,
        radius=radius_km,
        unit="km",
        sort="ASC",
        withdist=True,
    )
    if not raw_results:
        return []

    parsed: list[tuple[UUID, float]] = []
    for item in raw_results:
        member_raw, dist_raw = item[0], item[1]
        try:
            rider_id = UUID(str(member_raw))
            distance_km = float(dist_raw)
        except (ValueError, TypeError):
            continue
        parsed.append((rider_id, distance_km))

    if not parsed:
        return []

    presence_keys = [rider_online_key(rider_id) for rider_id, _ in parsed]
    presence_values = await redis_client.mget(presence_keys)

    online_candidates = [
        (rider_id, distance_km)
        for (rider_id, distance_km), online_flag in zip(parsed, presence_values, strict=True)
        if online_flag is not None
    ]
    online_candidates.sort(key=lambda pair: (pair[1], str(pair[0])))
    return online_candidates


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
