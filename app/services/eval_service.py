"""Evaluation actor provisioning service (only callable when ENABLE_EVAL_ENDPOINTS=true)."""

import logging
import math
import uuid
from random import SystemRandom

from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.core.exceptions import AppError
from app.core.security import create_access_token
from app.models.user import (
    REDIS_GEO_MAX_LAT,
    REDIS_GEO_MIN_LAT,
    CustomerProfile,
    RestaurantProfile,
    RiderProfile,
    User,
    UserRole,
)
from app.repositories.user_repository import bulk_add_eval_actors
from app.schemas.eval import EvalActor, EvalActorsRequest, EvalActorsResponse, EvalRiderActor
from app.services.location_service import remove_rider_locations, seed_rider_locations

logger = logging.getLogger(__name__)
_rng = SystemRandom()

# Spread evaluation actors within roughly 1.2 km of the requested anchor coordinate.
_MAX_OFFSET_KM = 1.2
_KM_PER_DEGREE_LAT = 111.32


def _nearby_coordinate(anchor_lat: float, anchor_lng: float) -> tuple[float, float]:
    """Generate a coordinate close to the anchor, clamped to Redis GEO bounds."""
    distance_km = _MAX_OFFSET_KM * math.sqrt(_rng.random())
    bearing = _rng.uniform(0.0, 2.0 * math.pi)
    delta_lat = (distance_km * math.cos(bearing)) / _KM_PER_DEGREE_LAT
    lat = max(REDIS_GEO_MIN_LAT, min(REDIS_GEO_MAX_LAT, anchor_lat + delta_lat))

    cos_lat = max(math.cos(math.radians(lat)), 1e-6)
    delta_lng = (distance_km * math.sin(bearing)) / (_KM_PER_DEGREE_LAT * cos_lat)
    lng = anchor_lng + delta_lng
    # Wrap longitude cleanly to [-180, 180].
    if lng > 180.0:
        lng -= 360.0
    elif lng < -180.0:
        lng += 360.0
    return round(lat, 6), round(lng, 6)


def _eval_email(role: UserRole, actor_id: uuid.UUID) -> str:
    return f"eval-{role.value.lower()}-{actor_id}@example.com"


async def provision_eval_actors(
    session: AsyncSession,
    redis_client: Redis,
    payload: EvalActorsRequest,
    settings: Settings,
) -> EvalActorsResponse:
    """Create evaluation riders, restaurants, and customers plus Redis rider locations.

    Note: PostgreSQL and Redis do not share a distributed atomic transaction. We flush
    PostgreSQL rows first, seed Redis locations, and then commit PostgreSQL. If Redis
    seeding fails, PostgreSQL rolls back cleanly. If PostgreSQL commit fails afterward,
    seeded Redis keys are removed on a best-effort basis.
    """
    users: list[User] = []
    restaurant_profiles: list[RestaurantProfile] = []
    rider_profiles: list[RiderProfile] = []
    customer_profiles: list[CustomerProfile] = []

    rider_locations: list[tuple[uuid.UUID, float, float]] = []
    rider_items: list[EvalRiderActor] = []
    restaurant_items: list[EvalActor] = []
    customer_items: list[EvalActor] = []

    for _ in range(payload.riders):
        actor_id = uuid.uuid4()
        lat, lng = _nearby_coordinate(payload.near.lat, payload.near.lng)
        users.append(
            User(
                id=actor_id,
                email=_eval_email(UserRole.RIDER, actor_id),
                password_hash=None,
                role=UserRole.RIDER,
                is_active=True,
            )
        )
        rider_profiles.append(RiderProfile(user_id=actor_id, capacity=payload.rider_capacity))
        rider_locations.append((actor_id, lat, lng))
        rider_items.append(
            EvalRiderActor(
                id=actor_id,
                token=create_access_token(user_id=actor_id, role=UserRole.RIDER, settings=settings),
                capacity=payload.rider_capacity,
            )
        )

    for index in range(payload.restaurants):
        actor_id = uuid.uuid4()
        lat, lng = _nearby_coordinate(payload.near.lat, payload.near.lng)
        users.append(
            User(
                id=actor_id,
                email=_eval_email(UserRole.RESTAURANT, actor_id),
                password_hash=None,
                role=UserRole.RESTAURANT,
                is_active=True,
            )
        )
        restaurant_profiles.append(
            RestaurantProfile(
                user_id=actor_id,
                name=f"Eval Restaurant {index + 1} ({str(actor_id)[:8]})",
                lat=lat,
                lng=lng,
            )
        )
        restaurant_items.append(
            EvalActor(
                id=actor_id,
                token=create_access_token(
                    user_id=actor_id,
                    role=UserRole.RESTAURANT,
                    settings=settings,
                ),
            )
        )

    for _ in range(payload.customers):
        actor_id = uuid.uuid4()
        lat, lng = _nearby_coordinate(payload.near.lat, payload.near.lng)
        users.append(
            User(
                id=actor_id,
                email=_eval_email(UserRole.CUSTOMER, actor_id),
                password_hash=None,
                role=UserRole.CUSTOMER,
                is_active=True,
            )
        )
        customer_profiles.append(
            CustomerProfile(user_id=actor_id, default_lat=lat, default_lng=lng)
        )
        customer_items.append(
            EvalActor(
                id=actor_id,
                token=create_access_token(
                    user_id=actor_id,
                    role=UserRole.CUSTOMER,
                    settings=settings,
                ),
            )
        )

    redis_seeded = False
    seeded_rider_ids = [rider_id for rider_id, _, _ in rider_locations]
    try:
        await bulk_add_eval_actors(
            session,
            users=users,
            restaurants=restaurant_profiles,
            riders=rider_profiles,
            customers=customer_profiles,
        )
        await seed_rider_locations(
            redis_client,
            rider_locations,
            offline_timeout_seconds=settings.rider_offline_timeout_seconds,
        )
        redis_seeded = bool(seeded_rider_ids)
        await session.commit()
    except (RedisError, OSError) as exc:
        await session.rollback()
        logger.warning(
            "Failed to seed evaluation rider locations in Redis",
            extra={"error": type(exc).__name__, "rider_count": payload.riders},
        )
        raise AppError(
            status_code=503,
            code="REDIS_UNAVAILABLE",
            message="Failed to seed rider locations in Redis.",
        ) from exc
    except SQLAlchemyError as exc:
        await session.rollback()
        if redis_seeded:
            try:
                await remove_rider_locations(redis_client, seeded_rider_ids)
            except (RedisError, OSError) as cleanup_exc:
                logger.warning(
                    "Best-effort Redis cleanup failed after DB error",
                    extra={"error": type(cleanup_exc).__name__},
                )
        logger.warning(
            "Failed to persist evaluation actors in PostgreSQL",
            extra={"error": type(exc).__name__},
        )
        raise AppError(
            status_code=503,
            code="DATABASE_UNAVAILABLE",
            message="Failed to persist evaluation actors in PostgreSQL.",
        ) from exc

    logger.info(
        "Provisioned evaluation actors",
        extra={
            "riders": payload.riders,
            "restaurants": payload.restaurants,
            "customers": payload.customers,
            "rider_capacity": payload.rider_capacity,
        },
    )
    return EvalActorsResponse(
        riders=rider_items,
        restaurants=restaurant_items,
        customers=customer_items,
    )
