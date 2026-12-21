"""Rider offer listing and concurrency-safe offer acceptance service."""

import logging
from uuid import UUID

from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppError
from app.models.order import OfferStatus, Order, OrderStatus
from app.models.user import User
from app.repositories.dispatch_repository import (
    complete_dispatch_job,
    get_authoritative_rider_load,
    get_db_clock_now,
    get_dispatch_job_by_order_id,
    get_offer_by_id,
    get_offer_routing_info,
    list_valid_pending_offers_for_rider,
    lock_rider_profile_with_active_flag,
)
from app.repositories.order_repository import get_order_by_id
from app.schemas.riders import RiderOfferItem, RiderOffersResponse
from app.services.location_service import is_rider_online
from app.services.tracking_pubsub import publish_order_event

logger = logging.getLogger(__name__)


async def get_rider_offers(
    session: AsyncSession,
    *,
    rider_id: UUID,
) -> RiderOffersResponse:
    """Return only currently valid unexpired PENDING offers for the authenticated rider."""
    rows = await list_valid_pending_offers_for_rider(session, rider_id)
    return RiderOffersResponse(
        offers=[RiderOfferItem(offer_id=offer_id, order_id=order_id) for offer_id, order_id in rows]
    )


async def accept_rider_offer(
    session: AsyncSession,
    redis_client: Redis,
    *,
    rider_user: User,
    offer_id: UUID,
) -> Order:
    """Atomically accept a pending offer and assign the order under strict row locks.

    Lock acquisition order matches the dispatch worker and order lifecycle service:
      1. orders
      2. dispatch_jobs (when present)
      3. rider_profiles
      4. offers

    Repeated acceptance of an already-ACCEPTED offer by the same rider returns the
    assigned order idempotently without mutating state.
    """
    routing = await get_offer_routing_info(session, offer_id)
    if routing is None:
        raise AppError(
            status_code=404,
            code="OFFER_NOT_FOUND",
            message="Offer not found.",
        )
    order_id, routed_rider_id = routing
    if routed_rider_id != rider_user.id:
        raise AppError(
            status_code=403,
            code="FORBIDDEN",
            message="You do not have permission to accept this offer.",
        )

    # Acquire locks strictly in canonical order: Order -> DispatchJob -> RiderProfile -> Offer.
    order = await get_order_by_id(session, order_id, for_update=True)
    if order is None:
        await session.rollback()
        raise AppError(
            status_code=404,
            code="ORDER_NOT_FOUND",
            message="Order not found.",
        )

    job = await get_dispatch_job_by_order_id(session, order_id, for_update=True)

    rider_row = await lock_rider_profile_with_active_flag(session, rider_user.id)
    if rider_row is None:
        await session.rollback()
        raise AppError(
            status_code=403,
            code="FORBIDDEN",
            message="Rider profile is unavailable.",
        )
    rider_profile, rider_active = rider_row
    if not rider_active:
        await session.rollback()
        raise AppError(
            status_code=403,
            code="FORBIDDEN",
            message="Rider account is inactive.",
        )

    offer = await get_offer_by_id(session, offer_id, for_update=True)
    if offer is None:
        await session.rollback()
        raise AppError(
            status_code=404,
            code="OFFER_NOT_FOUND",
            message="Offer not found.",
        )
    if offer.rider_id != rider_user.id:
        await session.rollback()
        raise AppError(
            status_code=403,
            code="FORBIDDEN",
            message="You do not have permission to accept this offer.",
        )

    # Idempotent retry when this legitimate rider already accepted this offer and owns the order.
    if (
        offer.status == OfferStatus.ACCEPTED
        and order.rider_id == rider_user.id
        and order.status != OrderStatus.CANCELLED
    ):
        await session.commit()
        return order

    # Use database clock_timestamp() AFTER all locks are held to prevent lock-wait deadline skew.
    db_now = await get_db_clock_now(session)

    if order.rider_id is not None and order.rider_id != rider_user.id:
        await session.rollback()
        raise AppError(
            status_code=409,
            code="ORDER_ALREADY_ASSIGNED",
            message="Order has already been assigned to another rider.",
        )
    if order.rider_id is not None:
        await session.rollback()
        raise AppError(
            status_code=409,
            code="ORDER_ALREADY_ASSIGNED",
            message="Order is already assigned.",
        )
    if order.status != OrderStatus.READY:
        await session.rollback()
        raise AppError(
            status_code=409,
            code="OFFER_NOT_AVAILABLE",
            message=f"Order in status {order.status.value} cannot be accepted for delivery.",
        )
    if offer.status == OfferStatus.EXPIRED:
        await session.rollback()
        raise AppError(
            status_code=409,
            code="OFFER_EXPIRED",
            message="Offer has expired.",
        )
    if offer.status != OfferStatus.PENDING:
        await session.rollback()
        raise AppError(
            status_code=409,
            code="OFFER_NOT_AVAILABLE",
            message=f"Offer in status {offer.status.value} cannot be accepted.",
        )
    if offer.expires_at <= db_now:
        await session.rollback()
        raise AppError(
            status_code=409,
            code="OFFER_EXPIRED",
            message="Offer has expired.",
        )

    # Fail closed if online presence cannot be confirmed in Redis.
    try:
        online = await is_rider_online(redis_client, rider_user.id)
    except (RedisError, OSError) as exc:
        await session.rollback()
        logger.warning(
            "Redis presence check failed during offer acceptance",
            extra={"error": type(exc).__name__, "rider_id": str(rider_user.id)},
        )
        raise AppError(
            status_code=503,
            code="REDIS_UNAVAILABLE",
            message="Unable to verify rider online status right now.",
        ) from exc

    if not online:
        await session.rollback()
        raise AppError(
            status_code=409,
            code="RIDER_OFFLINE",
            message="Rider must be online to accept an offer.",
        )

    # Authoritative capacity check: this offer is still PENDING & unexpired, so it is
    # already included in `unexpired_pending_offers`. Accepting converts that reserved
    # slot into an active assignment without double-counting.
    active_orders, unexpired_pending_offers = await get_authoritative_rider_load(
        session,
        rider_user.id,
        now=db_now,
    )
    if active_orders + unexpired_pending_offers > rider_profile.capacity:
        await session.rollback()
        raise AppError(
            status_code=409,
            code="RIDER_CAPACITY_EXCEEDED",
            message="Rider has reached maximum concurrent delivery capacity.",
        )

    offer.status = OfferStatus.ACCEPTED
    offer.accepted_at = db_now
    order.rider_id = rider_user.id
    order.assigned_at = db_now
    if job is not None:
        await complete_dispatch_job(session, job=job)

    await session.commit()
    await session.refresh(order)

    # Publish strictly after PostgreSQL commit (only for new assignment, not idempotent retry).
    await publish_order_event(redis_client, order.id, "rider_assigned")

    logger.info(
        "Offer accepted and order assigned",
        extra={
            "offer_id": str(offer.id),
            "order_id": str(order.id),
            "rider_id": str(rider_user.id),
        },
    )
    return order
