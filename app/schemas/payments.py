"""Pydantic schemas for payment webhook events."""

from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models.order import PaymentStatus
from app.schemas.orders import parse_money_amount

SUPPORTED_PAYMENT_EVENT_TYPE = "payment.succeeded"


class PaymentWebhookData(BaseModel):
    """Payment webhook `data` object."""

    model_config = ConfigDict(extra="forbid")

    order_id: UUID
    amount: Decimal

    @field_validator("amount", mode="before")
    @classmethod
    def _validate_amount(cls, value: Any) -> Decimal:
        return parse_money_amount(value)


class PaymentWebhookPayload(BaseModel):
    """Body contract for POST /api/payments/webhook."""

    model_config = ConfigDict(extra="ignore")

    id: str = Field(min_length=1, max_length=255)
    type: str = Field(min_length=1, max_length=100)
    data: PaymentWebhookData

    @field_validator("id", mode="after")
    @classmethod
    def _strip_event_id(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("Webhook event id must not be blank.")
        return stripped


class PaymentWebhookResponse(BaseModel):
    """Confirmation payload returned after a payment webhook is processed."""

    status: Literal["processed"] = "processed"
    event_id: str
    order_id: UUID
    payment_status: PaymentStatus
