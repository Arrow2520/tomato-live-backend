"""Rider offer listing and concurrency-safe offer acceptance service."""

import logging
from datetime import datetime
from uuid import UUID, uuid4

from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.core.exceptions import AppError
from app.models.order import DispatchJob, DispatchJobStatus, Offer, OfferStatus, Order, OrderStatus
from app.models.user import User
from app.repositories.dispatch_repository import (
    complete_dispatch_job,
    get_authoritative_rider_load,
    get_db_clock_now,
    get_dispatch_job_by_order_id,
    get_offer_by_id,
    get_offer_routing_info,
    get_rider_existing_batch_orders,
    list_valid_pending_offers_for_rider,
    lock_rider_profile_with_active_flag,
)
from app.repositories.order_repository import get_order_by_id
from app.schemas.riders import RiderOfferItem, RiderOffersResponse
from app.services.batching_service import BatchOrderPoint, evaluate_two_order_batch
from app.services.location_service import is_rider_online, rider_location_key
from app.services.tracking_pubsub import publish_order_event

logger = logging.getLogger(__name__)


async def _expire_incompatible_offer(
    session: AsyncSession,
    *,
    offer: Offer,
    job: DispatchJob | None,
    db_now: datetime,
    reason: str,
) -> None:
    """Expire an offer that lost batch compatibility and wake its dispatch job."""
    offer.status = OfferStatus.EXPIRED
    offer.expired_at = db_now
    if job is not None and job.status in (DispatchJobStatus.PENDING, DispatchJobStatus.PROCESSING):
        job.status = DispatchJobStatus.PENDING
        job.run_at = db_now
        job.lease_token = None
        job.lease_expires_at = None
        job.last_error = f"batch_incompatible:{reason}"
    await session.commit()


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
    settings: Settings | None = None,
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

    # Revalidate route-compatible batching under the rider lock (never locks partner orders).
    check_batch = offer.is_batched or (settings is not None and settings.enable_route_batching)
    if check_batch:
        resolved_settings = settings or Settings(_env_file=None)  # type: ignore[call-arg]
        existing_orders = await get_rider_existing_batch_orders(
            session,
            rider_user.id,
            exclude_order_id=order.id,
            now=db_now,
        )
        if len(existing_orders) == 0:
            # Partner was cancelled/delivered before acceptance; rider is free to take solo.
            offer.is_batched = False
            offer.batched_with_order_id = None
            offer.batch_sequence = None
            offer.batch_existing_sequence = None
            order.batch_id = None
            order.batch_sequence = None
        elif len(existing_orders) >= resolved_settings.batch_max_orders_per_batch:
            await _expire_incompatible_offer(
                session,
                offer=offer,
                job=job,
                db_now=db_now,
                reason="max_batch_size_exceeded",
            )
            raise AppError(
                status_code=409,
                code="BATCH_INCOMPATIBLE",
                message="Batch limit exceeded for this rider.",
            )
        else:
            existing = existing_orders[0]
            if offer.is_batched and (
                offer.batched_with_order_id is not None
                and existing.id != offer.batched_with_order_id
            ):
                await _expire_incompatible_offer(
                    session,
                    offer=offer,
                    job=job,
                    db_now=db_now,
                    reason="partner_changed",
                )
                raise AppError(
                    status_code=409,
                    code="BATCH_INCOMPATIBLE",
                    message="Rider batch partner changed before acceptance.",
                )
            rider_lat: float | None = None
            rider_lng: float | None = None
            try:
                loc_hash = await redis_client.hgetall(rider_location_key(rider_user.id))
                if loc_hash and "lat" in loc_hash and "lng" in loc_hash:
                    rider_lat = float(loc_hash["lat"])
                    rider_lng = float(loc_hash["lng"])
            except (RedisError, OSError, ValueError, TypeError):
                pass

            # If the existing order already has a batch_id, allow acceptance ONLY
            # when completing the exact already-paired two-order batch (never a 3rd order).
            allow_existing_partner = False
            if existing.batch_id is not None:
                paired_check = (
                    await session.execute(
                        select(Offer.id).where(
                            Offer.order_id == existing.id,
                            Offer.status == OfferStatus.ACCEPTED,
                            Offer.is_batched.is_(True),
                            Offer.batched_with_order_id == order.id,
                        )
                    )
                ).scalar_one_or_none()
                allow_existing_partner = paired_check is not None

            evaluation = evaluate_two_order_batch(
                existing=BatchOrderPoint(
                    order_id=existing.id,
                    restaurant_id=existing.restaurant_id,
                    status=existing.status,
                    pickup_lat=existing.pickup_lat,
                    pickup_lng=existing.pickup_lng,
                    delivery_lat=existing.delivery_lat,
                    delivery_lng=existing.delivery_lng,
                    batch_id=existing.batch_id,
                ),
                candidate=BatchOrderPoint(
                    order_id=order.id,
                    restaurant_id=order.restaurant_id,
                    status=order.status,
                    pickup_lat=order.pickup_lat,
                    pickup_lng=order.pickup_lng,
                    delivery_lat=order.delivery_lat,
                    delivery_lng=order.delivery_lng,
                    batch_id=order.batch_id,
                ),
                rider_capacity=rider_profile.capacity,
                rider_lat=rider_lat,
                rider_lng=rider_lng,
                existing_load_count=len(existing_orders),
                allow_existing_batch_partner=allow_existing_partner,
                settings=resolved_settings,
            )
            if not evaluation.compatible:
                logger.info(
                    "Route batch acceptance rejected",
                    extra={
                        "offer_id": str(offer.id),
                        "order_id": str(order.id),
                        "existing_order_id": str(existing.id),
                        "rider_id": str(rider_user.id),
                        "reason": evaluation.rejection_reason,
                    },
                )
                await _expire_incompatible_offer(
                    session,
                    offer=offer,
                    job=job,
                    db_now=db_now,
                    reason=evaluation.rejection_reason or "incompatible",
                )
                raise AppError(
                    status_code=409,
                    code="BATCH_INCOMPATIBLE",
                    message=(
                        "Batch compatibility no longer holds: "
                        f"{evaluation.rejection_reason or 'incompatible'}."
                    ),
                )

            offer.is_batched = True
            offer.batched_with_order_id = existing.id
            offer.batch_sequence = evaluation.candidate_sequence
            offer.batch_existing_sequence = evaluation.existing_sequence
            offer.estimated_route_km = evaluation.combined_route_km
            offer.estimated_detour_km = evaluation.extra_distance_km
            order.batch_id = existing.batch_id or uuid4()
            order.batch_sequence = evaluation.candidate_sequence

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

    if offer.is_batched:
        logger.info(
            "Accepted batched dispatch offer",
            extra={
                "offer_id": str(offer.id),
                "order_id": str(order.id),
                "rider_id": str(rider_user.id),
                "batched_with_order_id": str(offer.batched_with_order_id),
                "batch_id": str(order.batch_id),
                "batch_sequence": offer.batch_sequence,
                "estimated_route_km": offer.estimated_route_km,
                "estimated_detour_km": offer.estimated_detour_km,
            },
        )
    else:
        logger.info(
            "Offer accepted and order assigned",
            extra={
                "offer_id": str(offer.id),
                "order_id": str(order.id),
                "rider_id": str(rider_user.id),
            },
        )
    return order
