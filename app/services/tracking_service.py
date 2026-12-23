"""Trusted order tracking snapshot service and pre-stream authorization helper.

Designed to be reused by both GET /api/orders/{id}/track (SSE) and future
Groq LLM support tool calls. All PostgreSQL reads use short-lived sessions so
long-lived SSE connections never hold a connection from the database pool.
"""

import logging
from datetime import UTC, datetime
from uuid import UUID

from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.core.exceptions import AppError
from app.core.security import BEARER_WWW_AUTHENTICATE, decode_access_token
from app.models.order import Order, OrderStatus
from app.models.user import User, UserRole
from app.repositories.dispatch_repository import (
    ACTIVE_ASSIGNED_ORDER_STATUSES,
    get_order_active_batch_info,
)
from app.repositories.order_repository import get_order_by_id
from app.repositories.user_repository import get_user_by_id
from app.schemas.tracking import TrackingSnapshot
from app.services.eta_service import estimate_batched_second_stop_eta, estimate_order_eta
from app.services.location_service import rider_location_key, rider_online_key

logger = logging.getLogger(__name__)

TERMINAL_TRACKING_STATUSES = frozenset({OrderStatus.DELIVERED, OrderStatus.CANCELLED})


async def get_active_order_ids_for_rider(
    sessionmaker: async_sessionmaker[AsyncSession],
    rider_id: UUID,
) -> list[UUID]:
    """Return active assigned order IDs (READY, PICKED_UP) for a rider."""
    async with sessionmaker() as session:
        result = await session.execute(
            select(Order.id).where(
                Order.rider_id == rider_id,
                Order.status.in_(ACTIVE_ASSIGNED_ORDER_STATUSES),
            )
        )
        return list(result.scalars().all())


async def authorize_tracking_stream(
    sessionmaker: async_sessionmaker[AsyncSession],
    *,
    order_id: UUID,
    raw_token: str | None,
    settings: Settings,
) -> tuple[UUID, datetime]:
    """Verify bearer JWT, active user, order existence, and tracking permission.

    Uses a short-lived session that closes BEFORE SSE streaming starts so no
    PostgreSQL connection remains checked out for the stream lifetime.

    Returns `(user_id, token_expires_at)`.
    """
    if not raw_token:
        raise AppError(
            status_code=401,
            code="NOT_AUTHENTICATED",
            message="Authentication credentials were not provided.",
            headers=BEARER_WWW_AUTHENTICATE,
        )

    token_payload = decode_access_token(raw_token, settings)

    async with sessionmaker() as session:
        user: User | None = await get_user_by_id(session, token_payload.subject)
        if user is None:
            raise AppError(
                status_code=401,
                code="INVALID_TOKEN",
                message="Authenticated user no longer exists.",
                headers=BEARER_WWW_AUTHENTICATE,
            )
        if not user.is_active:
            raise AppError(
                status_code=401,
                code="USER_INACTIVE",
                message="User account is inactive.",
                headers=BEARER_WWW_AUTHENTICATE,
            )
        if user.role != token_payload.role:
            raise AppError(
                status_code=401,
                code="INVALID_TOKEN",
                message="Authentication token role does not match current user role.",
                headers=BEARER_WWW_AUTHENTICATE,
            )

        order = await get_order_by_id(session, order_id)
        if order is None:
            raise AppError(
                status_code=404,
                code="ORDER_NOT_FOUND",
                message="Order not found.",
            )

        allowed = user.role == UserRole.ADMIN or (
            user.role == UserRole.CUSTOMER and order.customer_id == user.id
        )
        if not allowed:
            raise AppError(
                status_code=403,
                code="FORBIDDEN",
                message="You do not have permission to track this order.",
            )

        return user.id, token_payload.expires_at


def _parse_location_hash(
    raw_hash: dict[str, str],
) -> tuple[float | None, float | None, datetime | None]:
    if not raw_hash:
        return None, None, None
    lat: float | None = None
    lng: float | None = None
    last_seen: datetime | None = None
    try:
        if "lat" in raw_hash and "lng" in raw_hash:
            lat = float(raw_hash["lat"])
            lng = float(raw_hash["lng"])
    except (ValueError, TypeError):
        lat = None
        lng = None
    raw_seen = raw_hash.get("last_seen")
    if raw_seen:
        try:
            last_seen = datetime.fromisoformat(raw_seen)
        except ValueError:
            last_seen = None
    return lat, lng, last_seen


async def build_tracking_snapshot(
    sessionmaker: async_sessionmaker[AsyncSession],
    redis_client: Redis,
    *,
    order_id: UUID,
    settings: Settings,
) -> TrackingSnapshot | None:
    """Assemble a trusted snapshot from PostgreSQL (authoritative) and Redis (ephemeral)."""
    async with sessionmaker() as session:
        order = await get_order_by_id(session, order_id)
        if order is None:
            return None
        is_batched, batch_sequence, preceding_stop = await get_order_active_batch_info(
            session,
            order,
        )

    now = datetime.now(tz=UTC)
    lat: float | None = None
    lng: float | None = None
    last_seen: datetime | None = None
    rider_online: bool | None = None

    if order.rider_id is not None and order.status not in TERMINAL_TRACKING_STATUSES:
        try:
            async with redis_client.pipeline(transaction=False) as pipe:
                pipe.exists(rider_online_key(order.rider_id))
                pipe.hgetall(rider_location_key(order.rider_id))
                exists_flag, loc_hash = await pipe.execute()
            rider_online = bool(exists_flag)
            lat, lng, last_seen = _parse_location_hash(loc_hash or {})
        except (RedisError, OSError) as exc:
            logger.warning(
                "Redis lookup failed while building tracking snapshot",
                extra={"order_id": str(order_id), "error": type(exc).__name__},
            )
            rider_online = None
            lat = None
            lng = None
            last_seen = None

    if preceding_stop is not None:
        eta_seconds, eta_reason = estimate_batched_second_stop_eta(
            status=order.status,
            rider_online=rider_online,
            rider_lat=lat,
            rider_lng=lng,
            pickup_lat=order.pickup_lat,
            pickup_lng=order.pickup_lng,
            first_stop_lat=preceding_stop.preceding_delivery_lat,
            first_stop_lng=preceding_stop.preceding_delivery_lng,
            first_stop_status=preceding_stop.preceding_order_status,
            delivery_lat=order.delivery_lat,
            delivery_lng=order.delivery_lng,
            average_speed_kmh=settings.eta_average_speed_kmh,
            road_distance_factor=settings.eta_road_distance_factor,
            pickup_buffer_seconds=settings.eta_pickup_buffer_seconds,
        )
    else:
        eta_seconds, eta_reason = estimate_order_eta(
            status=order.status,
            rider_id=order.rider_id,
            rider_online=rider_online,
            rider_lat=lat,
            rider_lng=lng,
            pickup_lat=order.pickup_lat,
            pickup_lng=order.pickup_lng,
            delivery_lat=order.delivery_lat,
            delivery_lng=order.delivery_lng,
            average_speed_kmh=settings.eta_average_speed_kmh,
            road_distance_factor=settings.eta_road_distance_factor,
            pickup_buffer_seconds=settings.eta_pickup_buffer_seconds,
        )

    return TrackingSnapshot(
        order_id=order.id,
        status=order.status,
        payment_status=order.payment_status,
        rider_id=order.rider_id,
        lat=lat,
        lng=lng,
        rider_online=rider_online,
        last_seen=last_seen,
        eta_seconds=eta_seconds,
        eta_reason=eta_reason,
        updated_at=order.updated_at,
        timestamp=now,
        is_batched=is_batched,
        batch_sequence=batch_sequence,
    )


def classify_snapshot_change(
    previous: TrackingSnapshot,
    current: TrackingSnapshot,
) -> str | None:
    """Determine the SSE event type representing a meaningful snapshot change."""
    if current.status != previous.status:
        return "status_update"
    if current.rider_id != previous.rider_id:
        return "rider_assigned"
    if current.payment_status != previous.payment_status:
        return "payment_update"
    if (current.lat, current.lng) != (previous.lat, previous.lng):
        return "location_update"
    if (
        current.rider_online != previous.rider_online
        or current.eta_seconds != previous.eta_seconds
        or current.eta_reason != previous.eta_reason
    ):
        return "location_update" if current.rider_id is not None else "status_update"
    return None
