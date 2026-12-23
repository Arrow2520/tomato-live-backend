"""PostgreSQL data access helpers for orders, status history, payments, and dispatch jobs.

Repository functions never commit on their own so services retain full control
over transaction boundaries and row-level locking.
"""

from datetime import datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.order import (
    DispatchJob,
    DispatchJobStatus,
    Order,
    OrderStatus,
    OrderStatusHistory,
    PaymentEvent,
    PaymentStatus,
)
from app.models.user import CustomerProfile, RestaurantProfile, User


async def get_restaurant_with_active_flag(
    session: AsyncSession,
    restaurant_id: UUID,
) -> tuple[RestaurantProfile, bool] | None:
    """Return a restaurant profile paired with its owning user's is_active flag."""
    result = await session.execute(
        select(RestaurantProfile, User.is_active)
        .join(User, User.id == RestaurantProfile.user_id)
        .where(RestaurantProfile.user_id == restaurant_id)
    )
    row = result.one_or_none()
    if row is None:
        return None
    return row[0], bool(row[1])


async def get_customer_profile(
    session: AsyncSession,
    customer_id: UUID,
) -> CustomerProfile | None:
    """Fetch a customer profile by user UUID."""
    result = await session.execute(
        select(CustomerProfile).where(CustomerProfile.user_id == customer_id)
    )
    return result.scalar_one_or_none()


async def insert_order_if_absent(
    session: AsyncSession,
    *,
    customer_id: UUID,
    restaurant_id: UUID,
    total: Decimal,
    pickup_lat: float,
    pickup_lng: float,
    delivery_lat: float,
    delivery_lng: float,
    idempotency_key: str,
    request_hash: str,
) -> Order | None:
    """Atomically insert an order unless (customer_id, idempotency_key) already exists.

    Returns the inserted Order row if created by this call, or None on conflict.
    """
    stmt = (
        pg_insert(Order)
        .values(
            customer_id=customer_id,
            restaurant_id=restaurant_id,
            status=OrderStatus.PLACED,
            payment_status=PaymentStatus.PENDING,
            total=total,
            pickup_lat=pickup_lat,
            pickup_lng=pickup_lng,
            delivery_lat=delivery_lat,
            delivery_lng=delivery_lng,
            idempotency_key=idempotency_key,
            request_hash=request_hash,
        )
        .on_conflict_do_nothing(
            index_elements=[Order.customer_id, Order.idempotency_key],
        )
        .returning(Order)
    )
    result = await session.execute(stmt)
    return result.scalar_one_or_none()


async def get_order_by_idempotency_key(
    session: AsyncSession,
    customer_id: UUID,
    idempotency_key: str,
) -> Order | None:
    """Fetch an existing order scoped to (customer_id, idempotency_key)."""
    result = await session.execute(
        select(Order).where(
            Order.customer_id == customer_id,
            Order.idempotency_key == idempotency_key,
        )
    )
    return result.scalar_one_or_none()


async def get_order_by_id(
    session: AsyncSession,
    order_id: UUID,
    *,
    for_update: bool = False,
) -> Order | None:
    """Fetch an order by ID, optionally acquiring a FOR NO KEY UPDATE row lock.

    Uses `FOR NO KEY UPDATE` (key_share=True in SQLAlchemy) so concurrent updates
    to non-PK columns remain strictly serialized while never deadlocking against
    PostgreSQL's implicit FK `FOR KEY SHARE` checks on `orders.id`.
    """
    stmt = select(Order).where(Order.id == order_id)
    if for_update:
        stmt = stmt.with_for_update(key_share=True)
    result = await session.execute(stmt)
    return result.scalar_one_or_none()


def add_status_history(
    session: AsyncSession,
    *,
    order_id: UUID,
    previous_status: OrderStatus | None,
    new_status: OrderStatus,
    changed_by: UUID | None,
    reason: str | None = None,
) -> OrderStatusHistory:
    """Stage an immutable OrderStatusHistory record within the current transaction."""
    entry = OrderStatusHistory(
        order_id=order_id,
        previous_status=previous_status,
        new_status=new_status,
        changed_by=changed_by,
        reason=reason,
    )
    session.add(entry)
    return entry


async def create_dispatch_job_if_absent(
    session: AsyncSession,
    *,
    order_id: UUID,
    run_at: datetime,
) -> UUID | None:
    """Enqueue a single PENDING dispatch job per order using ON CONFLICT DO NOTHING."""
    stmt = (
        pg_insert(DispatchJob)
        .values(
            order_id=order_id,
            status=DispatchJobStatus.PENDING,
            run_at=run_at,
            attempts=0,
        )
        .on_conflict_do_nothing(index_elements=[DispatchJob.order_id])
        .returning(DispatchJob.id)
    )
    result = await session.execute(stmt)
    return result.scalar_one_or_none()


async def cancel_dispatch_job_for_order(
    session: AsyncSession,
    *,
    order_id: UUID,
) -> int:
    """Cancel any non-completed dispatch job for a cancelled order."""
    stmt = (
        update(DispatchJob)
        .where(
            DispatchJob.order_id == order_id,
            DispatchJob.status.in_((DispatchJobStatus.PENDING, DispatchJobStatus.PROCESSING)),
        )
        .values(
            status=DispatchJobStatus.CANCELLED,
            lease_token=None,
            lease_expires_at=None,
        )
    )
    result = await session.execute(stmt)
    return result.rowcount or 0


async def get_payment_event_by_provider_id(
    session: AsyncSession,
    provider_event_id: str,
) -> PaymentEvent | None:
    """Fetch a previously processed payment event by its unique provider event ID."""
    result = await session.execute(
        select(PaymentEvent).where(PaymentEvent.provider_event_id == provider_event_id)
    )
    return result.scalar_one_or_none()


async def insert_payment_event_if_absent(
    session: AsyncSession,
    *,
    provider_event_id: str,
    order_id: UUID,
    event_type: str,
    amount: Decimal,
    payload_hash: str,
    signature_timestamp: int,
) -> UUID | None:
    """Atomically persist a PaymentEvent unless provider_event_id was already stored."""
    stmt = (
        pg_insert(PaymentEvent)
        .values(
            provider_event_id=provider_event_id,
            order_id=order_id,
            event_type=event_type,
            amount=amount,
            payload_hash=payload_hash,
            signature_timestamp=signature_timestamp,
        )
        .on_conflict_do_nothing(index_elements=[PaymentEvent.provider_event_id])
        .returning(PaymentEvent.id)
    )
    result = await session.execute(stmt)
    return result.scalar_one_or_none()
