"""Deterministic, separately testable order delay classification service.

Distinguishes operational wait-time indicators from confirmed missed delivery
deadlines because orders do not currently store a promised delivery timestamp.
"""

from dataclasses import dataclass
from datetime import datetime

from app.config import Settings
from app.models.order import OrderStatus, PaymentStatus
from app.schemas.support import DelayReason, OrderContext

_STALE_DIAGNOSTIC_SECONDS = 300.0
_NO_RIDER_ERRORS = frozenset(
    {
        "no_online_candidates",
        "no_active_candidates",
        "insufficient_capacity",
        "candidates_on_cooldown",
        "insufficient_capacity_or_cooldown",
        "no_eligible_candidates",
    }
)
_INFRA_DISPATCH_ERRORS = frozenset({"redis_unavailable", "database_error"})


@dataclass(frozen=True, slots=True)
class DelayClassification:
    """Result of deterministic delay classification against real lifecycle timestamps."""

    reason: DelayReason
    delay_detected: bool | None
    waiting_seconds: int | None
    diagnostic_is_stale: bool = False


def _elapsed_seconds(as_of: datetime, since: datetime | None) -> int | None:
    if since is None:
        return None
    return max(0, int((as_of - since).total_seconds()))


def classify_order_delay(
    context: OrderContext,
    settings: Settings,
) -> DelayClassification:
    """Classify order status and operational delay indicators from authoritative context."""
    as_of = context.as_of
    status = context.status

    if status == OrderStatus.DELIVERED:
        return DelayClassification(
            reason=DelayReason.DELIVERED,
            delay_detected=False,
            waiting_seconds=None,
        )

    if status == OrderStatus.CANCELLED:
        return DelayClassification(
            reason=DelayReason.CANCELLED,
            delay_detected=False,
            waiting_seconds=None,
        )

    if status == OrderStatus.PLACED:
        if context.payment_status != PaymentStatus.SUCCEEDED:
            return DelayClassification(
                reason=DelayReason.PAYMENT_PENDING,
                delay_detected=False,
                waiting_seconds=_elapsed_seconds(as_of, context.created_at),
            )
        # No dedicated paid_at column exists; updated_at reflects when payment succeeded.
        paid_anchor = max(context.created_at, context.updated_at)
        waiting = _elapsed_seconds(as_of, paid_anchor)
        is_delayed = (
            waiting is not None and waiting >= settings.support_restaurant_acceptance_delay_seconds
        )
        return DelayClassification(
            reason=DelayReason.AWAITING_RESTAURANT_ACCEPTANCE,
            delay_detected=is_delayed,
            waiting_seconds=waiting,
        )

    if status == OrderStatus.ACCEPTED:
        waiting = _elapsed_seconds(as_of, context.accepted_at or context.updated_at)
        if waiting is not None and waiting >= settings.support_preparation_delay_seconds:
            return DelayClassification(
                reason=DelayReason.PREPARATION_DELAY,
                delay_detected=True,
                waiting_seconds=waiting,
            )
        return DelayClassification(
            reason=DelayReason.RESTAURANT_PREPARING,
            delay_detected=False,
            waiting_seconds=waiting,
        )

    if status == OrderStatus.READY:
        waiting = _elapsed_seconds(as_of, context.ready_at or context.updated_at)
        if context.rider_id is not None:
            if context.rider_online is False:
                is_delayed = (
                    waiting >= settings.support_dispatch_delay_seconds
                    if waiting is not None
                    else None
                )
                return DelayClassification(
                    reason=DelayReason.RIDER_OFFLINE,
                    delay_detected=is_delayed,
                    waiting_seconds=waiting,
                )
            if context.eta_reason == "LOCATION_UNAVAILABLE" or context.rider_online is None:
                is_delayed = (
                    waiting >= settings.support_dispatch_delay_seconds
                    if waiting is not None
                    else None
                )
                return DelayClassification(
                    reason=DelayReason.LOCATION_UNAVAILABLE,
                    delay_detected=is_delayed,
                    waiting_seconds=waiting,
                )
            is_delayed = (
                waiting >= settings.support_dispatch_delay_seconds if waiting is not None else False
            )
            return DelayClassification(
                reason=DelayReason.AWAITING_RIDER,
                delay_detected=is_delayed,
                waiting_seconds=waiting,
            )

        # Unassigned READY order: inspect active offers and dispatch diagnostics.
        diag_age = _elapsed_seconds(as_of, context.dispatch_job_updated_at)
        stale_diag = diag_age is not None and diag_age > _STALE_DIAGNOSTIC_SECONDS
        last_error = context.dispatch_job_last_error
        is_delayed = (
            waiting >= settings.support_dispatch_delay_seconds if waiting is not None else False
        )

        if context.pending_offer_active:
            return DelayClassification(
                reason=DelayReason.OFFER_PENDING,
                delay_detected=is_delayed,
                waiting_seconds=waiting,
                diagnostic_is_stale=stale_diag,
            )
        if last_error in _INFRA_DISPATCH_ERRORS and not stale_diag:
            return DelayClassification(
                reason=DelayReason.DISPATCH_UNAVAILABLE,
                delay_detected=True,
                waiting_seconds=waiting,
                diagnostic_is_stale=False,
            )
        if last_error in _NO_RIDER_ERRORS and not stale_diag:
            return DelayClassification(
                reason=DelayReason.NO_AVAILABLE_RIDER,
                delay_detected=True,
                waiting_seconds=waiting,
                diagnostic_is_stale=False,
            )
        return DelayClassification(
            reason=DelayReason.AWAITING_RIDER,
            delay_detected=is_delayed,
            waiting_seconds=waiting,
            diagnostic_is_stale=stale_diag,
        )

    if status == OrderStatus.PICKED_UP:
        waiting = _elapsed_seconds(as_of, context.picked_up_at or context.updated_at)
        if context.rider_online is False:
            return DelayClassification(
                reason=DelayReason.RIDER_OFFLINE,
                delay_detected=None,
                waiting_seconds=waiting,
            )
        if context.eta_reason == "LOCATION_UNAVAILABLE" or context.rider_online is None:
            return DelayClassification(
                reason=DelayReason.LOCATION_UNAVAILABLE,
                delay_detected=None,
                waiting_seconds=waiting,
            )
        return DelayClassification(
            reason=DelayReason.DELIVERY_IN_PROGRESS,
            delay_detected=False,
            waiting_seconds=waiting,
        )

    return DelayClassification(
        reason=DelayReason.UNKNOWN, delay_detected=None, waiting_seconds=None
    )
