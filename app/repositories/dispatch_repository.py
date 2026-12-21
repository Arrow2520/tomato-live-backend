"""PostgreSQL data access helpers for offers, rider capacity, and dispatch jobs.

All functions keep transaction control with the caller and rely on PostgreSQL
`clock_timestamp()` after acquiring row locks so deadline checks never drift under
lock wait contention.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.order import (
    DispatchJob,
    DispatchJobStatus,
    Offer,
    OfferStatus,
    Order,
    OrderStatus,
)
from app.models.user import RiderProfile, User, UserRole

ACTIVE_ASSIGNED_ORDER_STATUSES = (OrderStatus.READY, OrderStatus.PICKED_UP)


@dataclass(frozen=True, slots=True)
class ClaimedDispatchJob:
    """Metadata returned by a short queue-claim transaction."""

    job_id: UUID
    order_id: UUID
    lease_token: UUID
    attempts: int


@dataclass(frozen=True, slots=True)
class CandidateSnapshot:
    """Unlocked batch snapshot used strictly as a dispatch-selection optimization."""

    rider_id: UUID
    capacity: int
    used_capacity: int
    previously_offered: bool
    last_expired_at: datetime | None


async def get_db_clock_now(session: AsyncSession) -> datetime:
    """Return PostgreSQL's real current wall clock (`clock_timestamp()`)."""
    result = await session.execute(select(func.clock_timestamp()))
    now: datetime = result.scalar_one()
    return now


async def claim_due_dispatch_jobs(
    session: AsyncSession,
    *,
    batch_size: int,
    lease_seconds: int,
) -> list[ClaimedDispatchJob]:
    """Claim due PENDING jobs or abandoned PROCESSING jobs via SKIP LOCKED.

    Callers must commit immediately after this query so queue locks are never held
    while acquiring order/rider/offer locks.
    """
    stmt = text(
        """
        WITH due_jobs AS (
            SELECT id
            FROM dispatch_jobs
            WHERE (status = 'PENDING' AND run_at <= clock_timestamp())
               OR (status = 'PROCESSING' AND lease_expires_at <= clock_timestamp())
            ORDER BY run_at ASC, created_at ASC
            LIMIT :batch_size
            FOR UPDATE SKIP LOCKED
        )
        UPDATE dispatch_jobs AS dj
        SET status = 'PROCESSING',
            lease_token = gen_random_uuid(),
            lease_expires_at = clock_timestamp() + make_interval(secs => :lease_seconds),
            attempts = dj.attempts + 1,
            updated_at = clock_timestamp()
        FROM due_jobs
        WHERE dj.id = due_jobs.id
        RETURNING dj.id, dj.order_id, dj.lease_token, dj.attempts
        """
    )
    result = await session.execute(
        stmt,
        {"batch_size": batch_size, "lease_seconds": lease_seconds},
    )
    return [
        ClaimedDispatchJob(
            job_id=row.id,
            order_id=row.order_id,
            lease_token=row.lease_token,
            attempts=row.attempts,
        )
        for row in result.all()
    ]


async def get_dispatch_job_by_order_id(
    session: AsyncSession,
    order_id: UUID,
    *,
    for_update: bool = False,
) -> DispatchJob | None:
    """Fetch a dispatch job by its unique order_id, optionally locked FOR UPDATE."""
    stmt = select(DispatchJob).where(DispatchJob.order_id == order_id)
    if for_update:
        stmt = stmt.with_for_update()
    result = await session.execute(stmt)
    return result.scalar_one_or_none()


async def lock_rider_profile_with_active_flag(
    session: AsyncSession,
    rider_id: UUID,
) -> tuple[RiderProfile, bool] | None:
    """Acquire a FOR UPDATE lock on rider_profiles and return active user status."""
    locked = await session.execute(
        select(RiderProfile).where(RiderProfile.user_id == rider_id).with_for_update()
    )
    profile = locked.scalar_one_or_none()
    if profile is None:
        return None
    active_result = await session.execute(
        select(User.is_active, User.role).where(User.id == rider_id)
    )
    row = active_result.one_or_none()
    if row is None:
        return None
    is_active = bool(row.is_active) and row.role == UserRole.RIDER
    return profile, is_active


async def get_authoritative_rider_load(
    session: AsyncSession,
    rider_id: UUID,
    *,
    now: datetime,
) -> tuple[int, int]:
    """Return `(active_assigned_orders, unexpired_pending_offers)` for a locked rider."""
    active_orders_result = await session.execute(
        select(func.count())
        .select_from(Order)
        .where(
            Order.rider_id == rider_id,
            Order.status.in_(ACTIVE_ASSIGNED_ORDER_STATUSES),
        )
    )
    pending_offers_result = await session.execute(
        select(func.count())
        .select_from(Offer)
        .where(
            Offer.rider_id == rider_id,
            Offer.status == OfferStatus.PENDING,
            Offer.expires_at > now,
        )
    )
    return int(active_orders_result.scalar_one()), int(pending_offers_result.scalar_one())


async def get_candidate_snapshots(
    session: AsyncSession,
    *,
    order_id: UUID,
    rider_ids: Sequence[UUID],
    now: datetime,
) -> dict[UUID, CandidateSnapshot]:
    """Batch-fetch active rider capacity usage and offer history for an order."""
    if not rider_ids:
        return {}

    profiles_result = await session.execute(
        select(RiderProfile.user_id, RiderProfile.capacity)
        .join(User, User.id == RiderProfile.user_id)
        .where(
            RiderProfile.user_id.in_(rider_ids),
            User.is_active.is_(True),
            User.role == UserRole.RIDER,
        )
    )
    capacities: dict[UUID, int] = {row.user_id: int(row.capacity) for row in profiles_result.all()}
    if not capacities:
        return {}

    active_ids = list(capacities.keys())

    active_orders_result = await session.execute(
        select(Order.rider_id, func.count())
        .where(
            Order.rider_id.in_(active_ids),
            Order.status.in_(ACTIVE_ASSIGNED_ORDER_STATUSES),
        )
        .group_by(Order.rider_id)
    )
    order_counts: dict[UUID, int] = {
        row[0]: int(row[1]) for row in active_orders_result.all() if row[0] is not None
    }

    pending_offers_result = await session.execute(
        select(Offer.rider_id, func.count())
        .where(
            Offer.rider_id.in_(active_ids),
            Offer.status == OfferStatus.PENDING,
            Offer.expires_at > now,
        )
        .group_by(Offer.rider_id)
    )
    offer_counts: dict[UUID, int] = {row[0]: int(row[1]) for row in pending_offers_result.all()}

    history_result = await session.execute(
        select(Offer.rider_id, func.count(), func.max(Offer.expired_at))
        .where(
            Offer.order_id == order_id,
            Offer.rider_id.in_(active_ids),
        )
        .group_by(Offer.rider_id)
    )
    offer_history: dict[UUID, tuple[bool, datetime | None]] = {
        row[0]: (int(row[1]) > 0, row[2]) for row in history_result.all()
    }

    snapshots: dict[UUID, CandidateSnapshot] = {}
    for rider_id, capacity in capacities.items():
        previously_offered, last_expired_at = offer_history.get(rider_id, (False, None))
        snapshots[rider_id] = CandidateSnapshot(
            rider_id=rider_id,
            capacity=capacity,
            used_capacity=order_counts.get(rider_id, 0) + offer_counts.get(rider_id, 0),
            previously_offered=previously_offered,
            last_expired_at=last_expired_at,
        )
    return snapshots


async def get_active_order_offers(
    session: AsyncSession,
    order_id: UUID,
    *,
    for_update: bool = False,
) -> tuple[Offer | None, Offer | None]:
    """Return `(pending_offer, accepted_offer)` for an order, optionally locked FOR UPDATE."""
    stmt = select(Offer).where(
        Offer.order_id == order_id,
        Offer.status.in_((OfferStatus.PENDING, OfferStatus.ACCEPTED)),
    )
    if for_update:
        stmt = stmt.with_for_update()
    result = await session.execute(stmt)
    pending: Offer | None = None
    accepted: Offer | None = None
    for offer in result.scalars().all():
        if offer.status == OfferStatus.PENDING:
            pending = offer
        elif offer.status == OfferStatus.ACCEPTED:
            accepted = offer
    return pending, accepted


async def get_last_expired_at_for_order_rider(
    session: AsyncSession,
    *,
    order_id: UUID,
    rider_id: UUID,
) -> datetime | None:
    """Return the most recent expired_at timestamp for (order_id, rider_id), if any."""
    result = await session.execute(
        select(func.max(Offer.expired_at)).where(
            Offer.order_id == order_id,
            Offer.rider_id == rider_id,
            Offer.status == OfferStatus.EXPIRED,
        )
    )
    return result.scalar_one_or_none()


async def get_offer_routing_info(
    session: AsyncSession,
    offer_id: UUID,
) -> tuple[UUID, UUID] | None:
    """Unlocked lookup returning `(order_id, rider_id)` to establish strict lock ordering."""
    result = await session.execute(
        select(Offer.order_id, Offer.rider_id).where(Offer.id == offer_id)
    )
    row = result.one_or_none()
    if row is None:
        return None
    return row.order_id, row.rider_id


async def get_offer_by_id(
    session: AsyncSession,
    offer_id: UUID,
    *,
    for_update: bool = False,
) -> Offer | None:
    """Fetch an offer by ID, optionally locked FOR UPDATE."""
    stmt = select(Offer).where(Offer.id == offer_id)
    if for_update:
        stmt = stmt.with_for_update()
    result = await session.execute(stmt)
    return result.scalar_one_or_none()


async def list_valid_pending_offers_for_rider(
    session: AsyncSession,
    rider_id: UUID,
) -> list[tuple[UUID, UUID]]:
    """Return unexpired `(offer_id, order_id)` pairs currently pending for a rider."""
    result = await session.execute(
        select(Offer.id, Offer.order_id)
        .where(
            Offer.rider_id == rider_id,
            Offer.status == OfferStatus.PENDING,
            Offer.expires_at > func.clock_timestamp(),
        )
        .order_by(Offer.created_at.asc(), Offer.id.asc())
    )
    return [(row.id, row.order_id) for row in result.all()]


async def cancel_pending_offers_for_order(
    session: AsyncSession,
    *,
    order_id: UUID,
    cancelled_at: datetime,
) -> int:
    """Cancel any PENDING offers for an order under the current transaction."""
    stmt = (
        update(Offer)
        .where(Offer.order_id == order_id, Offer.status == OfferStatus.PENDING)
        .values(status=OfferStatus.CANCELLED, cancelled_at=cancelled_at)
    )
    result = await session.execute(stmt)
    return result.rowcount or 0


async def complete_dispatch_job(
    session: AsyncSession,
    *,
    job: DispatchJob,
) -> None:
    """Mark a dispatch job COMPLETED and clear its processing lease."""
    job.status = DispatchJobStatus.COMPLETED
    job.lease_token = None
    job.lease_expires_at = None
    job.last_error = None


async def cancel_dispatch_job(
    session: AsyncSession,
    *,
    job: DispatchJob,
) -> None:
    """Mark a dispatch job CANCELLED and clear its processing lease."""
    job.status = DispatchJobStatus.CANCELLED
    job.lease_token = None
    job.lease_expires_at = None
