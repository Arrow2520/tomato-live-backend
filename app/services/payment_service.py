"""Transactional payment webhook processing service."""

from decimal import Decimal

from pydantic import ValidationError
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.core.exceptions import AppError
from app.core.webhook import compute_payload_hash, verify_webhook_signature
from app.models.order import OrderStatus, PaymentStatus
from app.repositories.order_repository import (
    get_order_by_id,
    get_payment_event_by_provider_id,
    insert_payment_event_if_absent,
)
from app.schemas.payments import (
    SUPPORTED_PAYMENT_EVENT_TYPE,
    PaymentWebhookPayload,
    PaymentWebhookResponse,
)
from app.services.tracking_pubsub import publish_order_event

_TWO_PLACES = Decimal("0.01")


async def process_payment_webhook(
    session: AsyncSession,
    *,
    raw_body: bytes,
    signature_header: str | None,
    settings: Settings,
    redis_client: Redis | None = None,
) -> PaymentWebhookResponse:
    """Verify HMAC-SHA256 signature and process a payment.succeeded event transactionally."""
    signature_timestamp = verify_webhook_signature(
        raw_body,
        signature_header,
        secret=settings.payment_webhook_secret,
        tolerance_seconds=settings.payment_webhook_tolerance_seconds,
    )

    try:
        payload = PaymentWebhookPayload.model_validate_json(raw_body)
    except ValidationError as exc:
        messages = []
        for err in exc.errors():
            loc = ".".join(str(part) for part in err.get("loc", ()))
            msg = err.get("msg", "Invalid value")
            messages.append(f"{loc}: {msg}" if loc else msg)
        detail = "; ".join(messages) if messages else "Invalid webhook payload."
        raise AppError(
            status_code=422,
            code="VALIDATION_ERROR",
            message=detail,
        ) from exc

    if payload.type != SUPPORTED_PAYMENT_EVENT_TYPE:
        raise AppError(
            status_code=400,
            code="UNSUPPORTED_WEBHOOK_EVENT",
            message=f"Unsupported payment event type: {payload.type}.",
        )

    payload_hash = compute_payload_hash(raw_body)

    # Lock the target order row first so concurrent webhook deliveries for the same
    # order serialize cleanly before replay/payment checks execute.
    order = await get_order_by_id(session, payload.data.order_id, for_update=True)
    if order is None:
        await session.rollback()
        raise AppError(
            status_code=404,
            code="ORDER_NOT_FOUND",
            message="Referenced order not found.",
        )

    existing_event = await get_payment_event_by_provider_id(session, payload.id)
    if existing_event is not None:
        await session.rollback()
        raise AppError(
            status_code=409,
            code="WEBHOOK_ALREADY_PROCESSED",
            message="This payment webhook event has already been processed.",
        )

    if order.status == OrderStatus.CANCELLED:
        await session.rollback()
        raise AppError(
            status_code=409,
            code="ORDER_CANCELLED",
            message="Cannot apply payment to a cancelled order.",
        )

    if order.payment_status == PaymentStatus.SUCCEEDED:
        await session.rollback()
        raise AppError(
            status_code=409,
            code="ORDER_ALREADY_PAID",
            message="Order payment has already succeeded.",
        )

    order_total = order.total.quantize(_TWO_PLACES)
    webhook_amount = payload.data.amount.quantize(_TWO_PLACES)
    if webhook_amount != order_total:
        await session.rollback()
        raise AppError(
            status_code=400,
            code="PAYMENT_AMOUNT_MISMATCH",
            message="Payment amount does not match the order total.",
        )

    inserted_event_id = await insert_payment_event_if_absent(
        session,
        provider_event_id=payload.id,
        order_id=order.id,
        event_type=payload.type,
        amount=webhook_amount,
        payload_hash=payload_hash,
        signature_timestamp=signature_timestamp,
    )
    if inserted_event_id is None:
        await session.rollback()
        raise AppError(
            status_code=409,
            code="WEBHOOK_ALREADY_PROCESSED",
            message="This payment webhook event has already been processed.",
        )

    order.payment_status = PaymentStatus.SUCCEEDED
    await session.commit()

    # Publish strictly after PostgreSQL commit; failures never fail the webhook response.
    await publish_order_event(redis_client, order.id, "payment_update")

    return PaymentWebhookResponse(
        status="processed",
        event_id=payload.id,
        order_id=order.id,
        payment_status=order.payment_status,
    )
