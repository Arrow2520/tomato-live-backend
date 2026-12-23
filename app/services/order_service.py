"""Order creation (idempotent), retrieval, and transactional state machine service."""

import hashlib
import json
from decimal import Decimal
from uuid import UUID

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppError
from app.models.order import OfferStatus, Order, OrderStatus, PaymentStatus
from app.models.user import User, UserRole
from app.repositories.dispatch_repository import (
    cancel_dispatch_job,
    get_active_order_offers,
    get_db_clock_now,
    get_dispatch_job_by_order_id,
    lock_rider_profile_with_active_flag,
)
from app.repositories.order_repository import (
    add_status_history,
    create_dispatch_job_if_absent,
    get_customer_profile,
    get_order_by_id,
    get_order_by_idempotency_key,
    get_restaurant_with_active_flag,
    insert_order_if_absent,
)
from app.schemas.orders import (
    MAX_IDEMPOTENCY_KEY_LENGTH,
    OrderCreateRequest,
    OrderStatusUpdateRequest,
)
from app.services.tracking_pubsub import publish_order_event

TERMINAL_ORDER_STATUSES = frozenset({OrderStatus.DELIVERED, OrderStatus.CANCELLED})
CANCELLABLE_ORDER_STATUSES = frozenset(
    {OrderStatus.PLACED, OrderStatus.ACCEPTED, OrderStatus.READY}
)
ALLOWED_FORWARD_TRANSITIONS: dict[OrderStatus, OrderStatus] = {
    OrderStatus.PLACED: OrderStatus.ACCEPTED,
    OrderStatus.ACCEPTED: OrderStatus.READY,
    OrderStatus.READY: OrderStatus.PICKED_UP,
    OrderStatus.PICKED_UP: OrderStatus.DELIVERED,
}


def validate_idempotency_key(raw_key: str | None) -> str:
    """Validate and normalize the Idempotency-Key request header."""
    if raw_key is None:
        raise AppError(
            status_code=400,
            code="IDEMPOTENCY_KEY_REQUIRED",
            message="Idempotency-Key header is required.",
        )
    key = raw_key.strip()
    if not key:
        raise AppError(
            status_code=400,
            code="INVALID_IDEMPOTENCY_KEY",
            message="Idempotency-Key header must not be blank.",
        )
    if len(key) > MAX_IDEMPOTENCY_KEY_LENGTH:
        raise AppError(
            status_code=400,
            code="INVALID_IDEMPOTENCY_KEY",
            message=f"Idempotency-Key header must not exceed {MAX_IDEMPOTENCY_KEY_LENGTH} chars.",
        )
    return key


def compute_order_request_hash(
    *,
    restaurant_id: UUID,
    total: Decimal,
    delivery_lat: float,
    delivery_lng: float,
) -> str:
    """Compute a stable SHA-256 hash over canonicalized order request inputs."""
    canonical = {
        "restaurant_id": str(restaurant_id),
        "total": f"{total:.2f}",
        "delivery_lat": f"{round(delivery_lat, 8):.8f}",
        "delivery_lng": f"{round(delivery_lng, 8):.8f}",
    }
    encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _user_can_view_order(user: User, order: Order) -> bool:
    if user.role == UserRole.ADMIN:
        return True
    if user.role == UserRole.CUSTOMER:
        return order.customer_id == user.id
    if user.role == UserRole.RESTAURANT:
        return order.restaurant_id == user.id
    if user.role == UserRole.RIDER:
        return order.rider_id is not None and order.rider_id == user.id
    return False


async def create_order(
    session: AsyncSession,
    *,
    current_user: User,
    payload: OrderCreateRequest,
    raw_idempotency_key: str | None,
) -> tuple[Order, bool]:
    """Create a PLACED order idempotently scoped to the authenticated customer.

    Returns `(order, created)` where `created=True` yields HTTP 201 and
    `created=False` yields HTTP 200 on exact replay.
    """
    idempotency_key = validate_idempotency_key(raw_idempotency_key)

    if payload.customer_id is not None and payload.customer_id != current_user.id:
        raise AppError(
            status_code=403,
            code="FORBIDDEN",
            message="customer_id must match the authenticated customer.",
        )

    explicit_coords = payload.resolve_explicit_delivery_coords()
    if explicit_coords is not None:
        delivery_lat, delivery_lng = explicit_coords
    else:
        customer_profile = await get_customer_profile(session, current_user.id)
        if (
            customer_profile is None
            or customer_profile.default_lat is None
            or customer_profile.default_lng is None
        ):
            raise AppError(
                status_code=422,
                code="VALIDATION_ERROR",
                message=(
                    "Delivery coordinates are required when no default customer location is saved."
                ),
            )
        delivery_lat = customer_profile.default_lat
        delivery_lng = customer_profile.default_lng

    restaurant_row = await get_restaurant_with_active_flag(session, payload.restaurant_id)
    if restaurant_row is None:
        raise AppError(
            status_code=404,
            code="RESTAURANT_NOT_FOUND",
            message="Restaurant not found.",
        )
    restaurant_profile, restaurant_active = restaurant_row
    if not restaurant_active:
        raise AppError(
            status_code=409,
            code="RESTAURANT_INACTIVE",
            message="Restaurant is not currently accepting orders.",
        )

    request_hash = compute_order_request_hash(
        restaurant_id=payload.restaurant_id,
        total=payload.total,
        delivery_lat=delivery_lat,
        delivery_lng=delivery_lng,
    )

    inserted = await insert_order_if_absent(
        session,
        customer_id=current_user.id,
        restaurant_id=payload.restaurant_id,
        total=payload.total,
        pickup_lat=restaurant_profile.lat,
        pickup_lng=restaurant_profile.lng,
        delivery_lat=delivery_lat,
        delivery_lng=delivery_lng,
        idempotency_key=idempotency_key,
        request_hash=request_hash,
    )

    if inserted is not None:
        add_status_history(
            session,
            order_id=inserted.id,
            previous_status=None,
            new_status=OrderStatus.PLACED,
            changed_by=current_user.id,
            reason="Order placed",
        )
        await session.commit()
        await session.refresh(inserted)
        return inserted, True

    existing = await get_order_by_idempotency_key(session, current_user.id, idempotency_key)
    if existing is None:
        await session.rollback()
        raise AppError(
            status_code=409,
            code="IDEMPOTENCY_KEY_CONFLICT",
            message="Could not resolve concurrent idempotent order request.",
        )

    if existing.request_hash != request_hash:
        await session.rollback()
        raise AppError(
            status_code=409,
            code="IDEMPOTENCY_KEY_CONFLICT",
            message="Idempotency-Key was already used with a different request payload.",
        )

    await session.commit()
    return existing, False


async def get_order_for_user(
    session: AsyncSession,
    *,
    order_id: UUID,
    current_user: User,
) -> Order:
    """Retrieve an order after verifying role-scoped access rules."""
    order = await get_order_by_id(session, order_id)
    if order is None:
        raise AppError(
            status_code=404,
            code="ORDER_NOT_FOUND",
            message="Order not found.",
        )
    if not _user_can_view_order(current_user, order):
        raise AppError(
            status_code=403,
            code="FORBIDDEN",
            message="You do not have permission to access this order.",
        )
    return order


def _authorize_and_validate_transition(
    *,
    current_user: User,
    order: Order,
    target_status: OrderStatus,
) -> None:
    current_status = order.status

    if target_status == OrderStatus.CANCELLED:
        if current_user.role == UserRole.RIDER:
            raise AppError(
                status_code=403,
                code="FORBIDDEN",
                message="Riders cannot cancel orders.",
            )
        if not _user_can_view_order(current_user, order):
            raise AppError(
                status_code=403,
                code="FORBIDDEN",
                message="You do not have permission to cancel this order.",
            )
        if current_status not in CANCELLABLE_ORDER_STATUSES:
            raise AppError(
                status_code=409,
                code="INVALID_STATUS_TRANSITION",
                message=f"Order in status {current_status.value} cannot be cancelled.",
            )
        if current_user.role == UserRole.CUSTOMER and current_status != OrderStatus.PLACED:
            raise AppError(
                status_code=409,
                code="INVALID_STATUS_TRANSITION",
                message="Customers may only cancel orders while in PLACED status.",
            )
        return

    # Reject terminal and repeated transitions cleanly (after checking caller relationship).
    if current_status in TERMINAL_ORDER_STATUSES or target_status == current_status:
        if not _user_can_view_order(current_user, order):
            raise AppError(
                status_code=403,
                code="FORBIDDEN",
                message="You do not have permission to modify this order.",
            )
        raise AppError(
            status_code=409,
            code="INVALID_STATUS_TRANSITION",
            message=(
                f"Cannot transition order from {current_status.value} to {target_status.value}."
            ),
        )

    expected_next = ALLOWED_FORWARD_TRANSITIONS.get(current_status)
    if target_status != expected_next:
        if not _user_can_view_order(current_user, order):
            raise AppError(
                status_code=403,
                code="FORBIDDEN",
                message="You do not have permission to modify this order.",
            )
        raise AppError(
            status_code=409,
            code="INVALID_STATUS_TRANSITION",
            message=(
                f"Cannot transition order from {current_status.value} to {target_status.value}."
            ),
        )

    if target_status in {OrderStatus.ACCEPTED, OrderStatus.READY}:
        if current_user.role != UserRole.RESTAURANT or order.restaurant_id != current_user.id:
            raise AppError(
                status_code=403,
                code="FORBIDDEN",
                message="Only the owning restaurant may perform this transition.",
            )
        if (
            target_status == OrderStatus.ACCEPTED
            and order.payment_status != PaymentStatus.SUCCEEDED
        ):
            raise AppError(
                status_code=409,
                code="PAYMENT_REQUIRED",
                message="Order payment must succeed before it can be accepted.",
            )
        return

    if target_status in {OrderStatus.PICKED_UP, OrderStatus.DELIVERED}:
        if current_user.role != UserRole.RIDER:
            raise AppError(
                status_code=403,
                code="FORBIDDEN",
                message="Only the assigned rider may perform this transition.",
            )
        if order.rider_id is None:
            raise AppError(
                status_code=409,
                code="RIDER_NOT_ASSIGNED",
                message="Order must have an assigned rider before pickup or delivery.",
            )
        if order.rider_id != current_user.id:
            raise AppError(
                status_code=403,
                code="FORBIDDEN",
                message="Only the assigned rider may perform this transition.",
            )
        return


async def transition_order_status(
    session: AsyncSession,
    *,
    order_id: UUID,
    current_user: User,
    payload: OrderStatusUpdateRequest,
    redis_client: Redis | None = None,
) -> Order:
    """Apply a concurrency-safe order status transition under a row-level FOR UPDATE lock."""
    order = await get_order_by_id(session, order_id, for_update=True)
    if order is None:
        await session.rollback()
        raise AppError(
            status_code=404,
            code="ORDER_NOT_FOUND",
            message="Order not found.",
        )

    previous_status = order.status
    target_status = payload.status

    try:
        _authorize_and_validate_transition(
            current_user=current_user,
            order=order,
            target_status=target_status,
        )
    except AppError:
        await session.rollback()
        raise

    now = await get_db_clock_now(session)
    order.status = target_status
    if target_status == OrderStatus.ACCEPTED:
        order.accepted_at = now
    elif target_status == OrderStatus.READY:
        order.ready_at = now
        await create_dispatch_job_if_absent(session, order_id=order.id, run_at=now)
    elif target_status == OrderStatus.PICKED_UP:
        # Canonical lock order: Order (pos 1, held) -> RiderProfile (pos 3).
        # Serializes pickup against concurrent batch offer creation/acceptance.
        if order.rider_id is not None:
            await lock_rider_profile_with_active_flag(session, order.rider_id)
        order.picked_up_at = now
    elif target_status == OrderStatus.DELIVERED:
        order.delivered_at = now
    elif target_status == OrderStatus.CANCELLED:
        order.cancelled_at = now
        # Strict canonical lock order: Order (1, held) -> DispatchJob (2) -> Rider (3) -> Offer (4).
        job = await get_dispatch_job_by_order_id(session, order.id, for_update=True)
        if job is not None and job.status.value in {"PENDING", "PROCESSING"}:
            await cancel_dispatch_job(session, job=job)
        if order.rider_id is not None:
            await lock_rider_profile_with_active_flag(session, order.rider_id)
        pending_offer, _ = await get_active_order_offers(session, order.id, for_update=True)
        if pending_offer is not None:
            pending_offer.status = OfferStatus.CANCELLED
            pending_offer.cancelled_at = now

    add_status_history(
        session,
        order_id=order.id,
        previous_status=previous_status,
        new_status=target_status,
        changed_by=current_user.id,
        reason=payload.reason,
    )

    await session.commit()
    await session.refresh(order)

    # Publish strictly after commit; failures are logged and never fail the transition.
    await publish_order_event(redis_client, order.id, "status_update")
    return order
