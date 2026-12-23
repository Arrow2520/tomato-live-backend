"""Asynchronous dispatch processing service enforcing strict PostgreSQL locking.

Lock acquisition order (identical across worker, acceptance, and cancellation):
  1. orders
  2. dispatch_jobs
  3. rider_profiles
  4. offers

Initial queue claims run in a separate short transaction locking only `dispatch_jobs`
with `SELECT ... FOR UPDATE SKIP LOCKED`, committing before any order-level locks are
acquired. All expiration and lease checks use PostgreSQL `clock_timestamp()` AFTER
acquiring locks.
"""

import logging
from dataclasses import replace
from datetime import timedelta
from uuid import UUID

from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.models.order import DispatchJob, DispatchJobStatus, Offer, OfferStatus, OrderStatus
from app.repositories.dispatch_repository import (
    ClaimedDispatchJob,
    cancel_dispatch_job,
    claim_due_dispatch_jobs,
    claim_due_dispatch_jobs_by_ids,
    complete_dispatch_job,
    get_active_order_offers,
    get_authoritative_rider_load,
    get_candidate_snapshots,
    get_db_clock_now,
    get_dispatch_job_by_order_id,
    get_last_expired_at_for_order_rider,
    get_rider_existing_batch_orders,
    list_due_dispatch_job_candidates,
    lock_rider_profile_with_active_flag,
)
from app.repositories.order_repository import get_order_by_id
from app.services.batching_service import BatchOrderPoint, evaluate_two_order_batch
from app.services.location_service import find_nearby_online_riders, rider_location_key
from app.services.surge_service import safe_score_due_dispatch_candidates

logger = logging.getLogger(__name__)


def _lease_is_valid(job: DispatchJob, claim: ClaimedDispatchJob, db_now) -> bool:
    return (
        job.status == DispatchJobStatus.PROCESSING
        and job.lease_token == claim.lease_token
        and job.lease_expires_at is not None
        and job.lease_expires_at > db_now
    )


async def claim_jobs(
    sessionmaker: async_sessionmaker[AsyncSession],
    *,
    batch_size: int,
    lease_seconds: int,
    redis_client: Redis | None = None,
    settings: Settings | None = None,
) -> list[ClaimedDispatchJob]:
    """Claim due or abandoned dispatch jobs in a short standalone transaction.

    When `ENABLE_SURGE_AWARE_DISPATCH=true` and `redis_client`/`settings` are
    supplied, orders are prioritized by bounded `wait_seconds + surge_boost`
    (with safe automatic fallback to FIFO claiming on any error).
    """
    use_surge = (
        settings is not None and settings.enable_surge_aware_dispatch and redis_client is not None
    )

    if not use_surge:
        async with sessionmaker() as session:
            try:
                claims = await claim_due_dispatch_jobs(
                    session,
                    batch_size=batch_size,
                    lease_seconds=lease_seconds,
                )
                await session.commit()
                return claims
            except SQLAlchemyError:
                await session.rollback()
                raise

    assert settings is not None and redis_client is not None
    # Short read-only lookahead + surge scoring (falls back to FIFO on error).
    decisions_by_job = {}
    ordered_ids: list[UUID] = []
    async with sessionmaker() as session:
        db_now = await get_db_clock_now(session)
        candidates = await list_due_dispatch_job_candidates(
            session,
            lookahead=max(batch_size, settings.surge_max_batch_lookahead),
        )
        if not candidates:
            return []
        decisions = await safe_score_due_dispatch_candidates(
            session,
            redis_client,
            candidates=candidates,
            db_now=db_now,
            settings=settings,
        )
        if decisions is not None:
            ordered_ids = [d.job_id for d in decisions]
            decisions_by_job = {d.job_id: d for d in decisions}

    async with sessionmaker() as session:
        try:
            if ordered_ids:
                claims = await claim_due_dispatch_jobs_by_ids(
                    session,
                    ordered_job_ids=ordered_ids,
                    batch_size=batch_size,
                    lease_seconds=lease_seconds,
                )
                enriched: list[ClaimedDispatchJob] = []
                for claim in claims:
                    dec = decisions_by_job.get(claim.job_id)
                    if dec is not None:
                        if dec.priority_boost > 0 or dec.zero_supply:
                            logger.info(
                                "Surge-aware dispatch priority applied",
                                extra={
                                    "order_id": str(claim.order_id),
                                    "cell": f"{dec.cell[0]}:{dec.cell[1]}",
                                    "local_demand": dec.local_demand,
                                    "available_supply": dec.available_supply,
                                    "demand_supply_ratio": dec.demand_supply_ratio,
                                    "wait_seconds": dec.wait_seconds,
                                    "priority_boost": dec.priority_boost,
                                    "zero_supply": dec.zero_supply,
                                },
                            )
                        enriched.append(
                            replace(
                                claim,
                                surge_ratio=dec.demand_supply_ratio,
                                surge_priority_boost=dec.priority_boost,
                            )
                        )
                    else:
                        enriched.append(claim)
                await session.commit()
                return enriched

            claims = await claim_due_dispatch_jobs(
                session,
                batch_size=batch_size,
                lease_seconds=lease_seconds,
            )
            await session.commit()
            return claims
        except SQLAlchemyError:
            await session.rollback()
            raise


async def _reschedule_if_lease_valid(
    sessionmaker: async_sessionmaker[AsyncSession],
    claim: ClaimedDispatchJob,
    *,
    delay_seconds: float,
    reason: str,
) -> str:
    """Release lease and reschedule a job for retry only if our lease is still authoritative."""
    async with sessionmaker() as session:
        order = await get_order_by_id(session, claim.order_id, for_update=True)
        job = await get_dispatch_job_by_order_id(session, claim.order_id, for_update=True)
        if job is None:
            await session.rollback()
            return "job_missing"
        db_now = await get_db_clock_now(session)
        if not _lease_is_valid(job, claim, db_now):
            await session.rollback()
            return "lease_lost"
        if order is None or order.status == OrderStatus.CANCELLED:
            await cancel_dispatch_job(session, job=job)
            await session.commit()
            return "cancelled"
        if order.status != OrderStatus.READY or order.rider_id is not None:
            await complete_dispatch_job(session, job=job)
            await session.commit()
            return "completed"

        job.status = DispatchJobStatus.PENDING
        job.run_at = db_now + timedelta(seconds=delay_seconds)
        job.lease_token = None
        job.lease_expires_at = None
        job.last_error = reason
        await session.commit()
        return f"rescheduled:{reason}"


async def _inspect_and_expire_existing_state(
    sessionmaker: async_sessionmaker[AsyncSession],
    claim: ClaimedDispatchJob,
) -> tuple[str, tuple[float, float] | None]:
    """Transaction A: validate lease, order eligibility, and expire stale pending offer.

    Releases all row locks before candidate search or attempting a new offer.
    When an expired offer is marked EXPIRED, the logical lease remains held so this
    worker can immediately redispatch (or another worker recovers if it crashes).
    """
    async with sessionmaker() as session:
        order = await get_order_by_id(session, claim.order_id, for_update=True)
        job = await get_dispatch_job_by_order_id(session, claim.order_id, for_update=True)
        if job is None:
            await session.rollback()
            return "job_missing", None

        db_now = await get_db_clock_now(session)
        if not _lease_is_valid(job, claim, db_now):
            await session.rollback()
            return "lease_lost", None

        if order is None or order.status == OrderStatus.CANCELLED:
            await cancel_dispatch_job(session, job=job)
            await session.commit()
            return "cancelled", None

        if order.status != OrderStatus.READY or order.rider_id is not None:
            await complete_dispatch_job(session, job=job)
            await session.commit()
            return "completed", None

        pending_offer, accepted_offer = await get_active_order_offers(
            session,
            order.id,
            for_update=True,
        )
        if accepted_offer is not None:
            await complete_dispatch_job(session, job=job)
            await session.commit()
            return "completed", None

        if pending_offer is not None:
            if pending_offer.expires_at > db_now:
                job.status = DispatchJobStatus.PENDING
                job.run_at = pending_offer.expires_at
                job.lease_token = None
                job.lease_expires_at = None
                job.last_error = None
                await session.commit()
                return "waiting_offer_expiry", None

            pending_offer.status = OfferStatus.EXPIRED
            pending_offer.expired_at = db_now
            pickup = (order.pickup_lat, order.pickup_lng)
            await session.commit()
            logger.info(
                "Expired stale dispatch offer",
                extra={
                    "order_id": str(claim.order_id),
                    "offer_id": str(pending_offer.id),
                    "rider_id": str(pending_offer.rider_id),
                },
            )
            return "dispatch", pickup

        pickup = (order.pickup_lat, order.pickup_lng)
        await session.commit()
        return "dispatch", pickup


async def _select_ordered_candidates(
    sessionmaker: async_sessionmaker[AsyncSession],
    redis_client: Redis,
    *,
    order_id: UUID,
    pickup_lat: float,
    pickup_lng: float,
    settings: Settings,
) -> tuple[list[tuple[UUID, float]], str | None]:
    """Select eligible riders in deterministic preference order (unlocked optimization)."""
    try:
        online_candidates = await find_nearby_online_riders(
            redis_client,
            lat=pickup_lat,
            lng=pickup_lng,
            radius_km=settings.dispatch_radius_km,
        )
    except (RedisError, OSError) as exc:
        logger.warning(
            "Redis GEO search failed during dispatch",
            extra={"error": type(exc).__name__, "order_id": str(order_id)},
        )
        return [], "redis_unavailable"

    if not online_candidates:
        return [], "no_online_candidates"

    candidate_ids = [rider_id for rider_id, _ in online_candidates]
    async with sessionmaker() as session:
        db_now = await get_db_clock_now(session)
        snapshots = await get_candidate_snapshots(
            session,
            order_id=order_id,
            rider_ids=candidate_ids,
            now=db_now,
        )

    if not snapshots:
        return [], "no_active_candidates"

    cooldown_delta = timedelta(seconds=settings.offer_retry_cooldown_seconds)
    eligible: list[tuple[bool, float, str, UUID]] = []
    saw_cooldown = False
    saw_full = False

    for rider_id, distance_km in online_candidates:
        snap = snapshots.get(rider_id)
        if snap is None:
            continue
        if (
            snap.last_expired_at is not None
            and settings.offer_retry_cooldown_seconds > 0
            and snap.last_expired_at + cooldown_delta > db_now
        ):
            saw_cooldown = True
            continue
        if snap.capacity - snap.used_capacity <= 0:
            saw_full = True
            continue
        eligible.append((snap.previously_offered, distance_km, str(rider_id), rider_id))

    if not eligible:
        if saw_full and not saw_cooldown:
            return [], "insufficient_capacity"
        if saw_cooldown and not saw_full:
            return [], "candidates_on_cooldown"
        if saw_full and saw_cooldown:
            return [], "insufficient_capacity_or_cooldown"
        return [], "no_eligible_candidates"

    eligible.sort(key=lambda item: (item[0], item[1], item[2]))
    return [(rider_id, distance_km) for _, distance_km, _, rider_id in eligible], None


async def _read_rider_coords_best_effort(
    redis_client: Redis,
    rider_id: UUID,
) -> tuple[float | None, float | None]:
    try:
        loc_hash = await redis_client.hgetall(rider_location_key(rider_id))
        if loc_hash and "lat" in loc_hash and "lng" in loc_hash:
            return float(loc_hash["lat"]), float(loc_hash["lng"])
    except (RedisError, OSError, ValueError, TypeError):
        pass
    return None, None


async def _try_create_offer_for_candidate(
    sessionmaker: async_sessionmaker[AsyncSession],
    claim: ClaimedDispatchJob,
    *,
    rider_id: UUID,
    distance_km: float,
    settings: Settings,
    redis_client: Redis | None = None,
) -> str:
    """Attempt offer creation for a single candidate inside its own locked transaction.

    Returns one of: `offer_created`, `candidate_unavailable`, `lease_lost`,
    `waiting_offer_expiry`, `completed`, `cancelled`.
    """
    rider_lat: float | None = None
    rider_lng: float | None = None
    if settings.enable_route_batching and redis_client is not None:
        rider_lat, rider_lng = await _read_rider_coords_best_effort(redis_client, rider_id)

    async with sessionmaker() as session:
        try:
            order = await get_order_by_id(session, claim.order_id, for_update=True)
            job = await get_dispatch_job_by_order_id(session, claim.order_id, for_update=True)
            if job is None:
                await session.rollback()
                return "cancelled"

            db_now = await get_db_clock_now(session)
            if not _lease_is_valid(job, claim, db_now):
                await session.rollback()
                return "lease_lost"

            if order is None or order.status == OrderStatus.CANCELLED:
                await cancel_dispatch_job(session, job=job)
                await session.commit()
                return "cancelled"

            if order.status != OrderStatus.READY or order.rider_id is not None:
                await complete_dispatch_job(session, job=job)
                await session.commit()
                return "completed"

            rider_row = await lock_rider_profile_with_active_flag(session, rider_id)
            if rider_row is None or not rider_row[1]:
                await session.rollback()
                return "candidate_unavailable"
            rider_profile = rider_row[0]

            # Re-read database clock AFTER acquiring rider lock.
            db_now = await get_db_clock_now(session)

            # Re-verify no active pending or accepted offer exists for this order.
            pending_offer, accepted_offer = await get_active_order_offers(
                session,
                order.id,
                for_update=True,
            )
            if accepted_offer is not None:
                await complete_dispatch_job(session, job=job)
                await session.commit()
                return "completed"
            if pending_offer is not None:
                if pending_offer.expires_at > db_now:
                    job.status = DispatchJobStatus.PENDING
                    job.run_at = pending_offer.expires_at
                    job.lease_token = None
                    job.lease_expires_at = None
                    job.last_error = None
                    await session.commit()
                    return "waiting_offer_expiry"
                await session.rollback()
                return "retry_now"

            # Re-verify retry cooldown under lock.
            if settings.offer_retry_cooldown_seconds > 0:
                last_expired_at = await get_last_expired_at_for_order_rider(
                    session,
                    order_id=order.id,
                    rider_id=rider_id,
                )
                if (
                    last_expired_at is not None
                    and last_expired_at + timedelta(seconds=settings.offer_retry_cooldown_seconds)
                    > db_now
                ):
                    await session.rollback()
                    return "candidate_unavailable"

            # Authoritative capacity recheck under rider lock.
            active_orders, unexpired_pending_offers = await get_authoritative_rider_load(
                session,
                rider_id,
                now=db_now,
            )
            current_load = active_orders + unexpired_pending_offers
            if current_load >= rider_profile.capacity:
                await session.rollback()
                return "candidate_unavailable"

            # Optional conservative route-compatible two-order batching check.
            is_batched = False
            batched_with_order_id: UUID | None = None
            batch_sequence: int | None = None
            batch_existing_sequence: int | None = None
            estimated_route_km: float | None = None
            estimated_detour_km: float | None = None
            route_savings_km: float | None = None

            if settings.enable_route_batching and current_load > 0:
                existing_orders = await get_rider_existing_batch_orders(
                    session,
                    rider_id,
                    exclude_order_id=order.id,
                    now=db_now,
                )
                if len(existing_orders) >= settings.batch_max_orders_per_batch:
                    logger.info(
                        "Route batch candidate rejected",
                        extra={
                            "order_id": str(order.id),
                            "rider_id": str(rider_id),
                            "reason": "max_batch_size_exceeded",
                        },
                    )
                    await session.rollback()
                    return "candidate_unavailable"
                if len(existing_orders) == 1:
                    existing = existing_orders[0]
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
                        existing_load_count=current_load,
                        settings=settings,
                    )
                    if not evaluation.compatible:
                        logger.info(
                            "Route batch candidate rejected",
                            extra={
                                "order_id": str(order.id),
                                "existing_order_id": str(existing.id),
                                "rider_id": str(rider_id),
                                "reason": evaluation.rejection_reason,
                                "estimated_route_km": evaluation.combined_route_km,
                                "estimated_detour_km": evaluation.extra_distance_km,
                                "detour_ratio": evaluation.detour_ratio,
                            },
                        )
                        await session.rollback()
                        return "candidate_unavailable"

                    is_batched = True
                    batched_with_order_id = existing.id
                    batch_sequence = evaluation.candidate_sequence
                    batch_existing_sequence = evaluation.existing_sequence
                    estimated_route_km = evaluation.combined_route_km
                    estimated_detour_km = evaluation.extra_distance_km
                    route_savings_km = evaluation.route_savings_km

            expires_at = db_now + timedelta(seconds=settings.offer_expiry_seconds)
            offer = Offer(
                order_id=order.id,
                rider_id=rider_id,
                status=OfferStatus.PENDING,
                distance_km=distance_km,
                created_at=db_now,
                expires_at=expires_at,
                is_batched=is_batched,
                batched_with_order_id=batched_with_order_id,
                batch_sequence=batch_sequence,
                batch_existing_sequence=batch_existing_sequence,
                estimated_route_km=estimated_route_km,
                estimated_detour_km=estimated_detour_km,
                surge_ratio=claim.surge_ratio,
                surge_priority_boost=claim.surge_priority_boost,
            )
            session.add(offer)

            job.status = DispatchJobStatus.PENDING
            job.run_at = expires_at
            job.lease_token = None
            job.lease_expires_at = None
            job.last_error = None

            await session.commit()
            if is_batched:
                logger.info(
                    "Created batched dispatch offer",
                    extra={
                        "order_id": str(order.id),
                        "offer_id": str(offer.id),
                        "rider_id": str(rider_id),
                        "batched_with_order_id": str(batched_with_order_id),
                        "batch_sequence": batch_sequence,
                        "batch_existing_sequence": batch_existing_sequence,
                        "estimated_route_km": estimated_route_km,
                        "estimated_detour_km": estimated_detour_km,
                        "route_savings_km": route_savings_km,
                        "distance_km": round(distance_km, 3),
                    },
                )
            else:
                logger.info(
                    "Created dispatch offer",
                    extra={
                        "order_id": str(order.id),
                        "offer_id": str(offer.id),
                        "rider_id": str(rider_id),
                        "distance_km": round(distance_km, 3),
                    },
                )
            return "offer_created"
        except IntegrityError:
            await session.rollback()
            return "retry_now"


async def process_claimed_job(
    sessionmaker: async_sessionmaker[AsyncSession],
    redis_client: Redis,
    claim: ClaimedDispatchJob,
    settings: Settings,
) -> str:
    """Process one claimed dispatch job end to end using short locked transactions."""
    try:
        outcome, pickup = await _inspect_and_expire_existing_state(sessionmaker, claim)
        if outcome != "dispatch" or pickup is None:
            return outcome

        candidates, empty_reason = await _select_ordered_candidates(
            sessionmaker,
            redis_client,
            order_id=claim.order_id,
            pickup_lat=pickup[0],
            pickup_lng=pickup[1],
            settings=settings,
        )
        if empty_reason == "redis_unavailable":
            return await _reschedule_if_lease_valid(
                sessionmaker,
                claim,
                delay_seconds=settings.dispatch_error_backoff_seconds,
                reason="redis_unavailable",
            )
        if not candidates:
            return await _reschedule_if_lease_valid(
                sessionmaker,
                claim,
                delay_seconds=settings.dispatch_no_rider_retry_seconds,
                reason=empty_reason or "no_eligible_candidates",
            )

        for rider_id, distance_km in candidates:
            attempt_result = await _try_create_offer_for_candidate(
                sessionmaker,
                claim,
                rider_id=rider_id,
                distance_km=distance_km,
                settings=settings,
                redis_client=redis_client,
            )
            if attempt_result == "candidate_unavailable":
                continue
            if attempt_result == "retry_now":
                return await _reschedule_if_lease_valid(
                    sessionmaker,
                    claim,
                    delay_seconds=0.1,
                    reason="concurrent_offer_change",
                )
            return attempt_result

        return await _reschedule_if_lease_valid(
            sessionmaker,
            claim,
            delay_seconds=settings.dispatch_no_rider_retry_seconds,
            reason="insufficient_capacity",
        )
    except (SQLAlchemyError, OSError) as exc:
        logger.warning(
            "Temporary error while processing dispatch job",
            extra={
                "order_id": str(claim.order_id),
                "job_id": str(claim.job_id),
                "error": type(exc).__name__,
            },
        )
        try:
            return await _reschedule_if_lease_valid(
                sessionmaker,
                claim,
                delay_seconds=settings.dispatch_error_backoff_seconds,
                reason="database_error",
            )
        except SQLAlchemyError:
            return "error_lease_will_expire"
