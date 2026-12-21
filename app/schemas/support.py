"""Pydantic schemas for AI customer support requests, tool validation, and responses."""

from datetime import datetime
from enum import StrEnum
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models.order import DispatchJobStatus, OrderStatus, PaymentStatus


class SupportIntent(StrEnum):
    """Strict allowlist of intents accepted by the get_order_context tool."""

    WHERE_IS_ORDER = "WHERE_IS_ORDER"
    WHY_LATE = "WHY_LATE"
    BOTH = "BOTH"
    UNSUPPORTED = "UNSUPPORTED"


class DelayReason(StrEnum):
    """Deterministic operational delay classification reason codes."""

    PAYMENT_PENDING = "PAYMENT_PENDING"
    AWAITING_RESTAURANT_ACCEPTANCE = "AWAITING_RESTAURANT_ACCEPTANCE"
    RESTAURANT_PREPARING = "RESTAURANT_PREPARING"
    PREPARATION_DELAY = "PREPARATION_DELAY"
    AWAITING_RIDER = "AWAITING_RIDER"
    OFFER_PENDING = "OFFER_PENDING"
    NO_AVAILABLE_RIDER = "NO_AVAILABLE_RIDER"
    DISPATCH_UNAVAILABLE = "DISPATCH_UNAVAILABLE"
    RIDER_OFFLINE = "RIDER_OFFLINE"
    LOCATION_UNAVAILABLE = "LOCATION_UNAVAILABLE"
    DELIVERY_IN_PROGRESS = "DELIVERY_IN_PROGRESS"
    DELIVERED = "DELIVERED"
    CANCELLED = "CANCELLED"
    UNKNOWN = "UNKNOWN"


class SupportToolArgs(BaseModel):
    """Strict schema validating Groq's tool call arguments for get_order_context."""

    model_config = ConfigDict(extra="forbid")

    intent: SupportIntent


class SupportAskRequest(BaseModel):
    """Request payload for POST /api/support/ask."""

    model_config = ConfigDict(extra="forbid")

    order_id: UUID
    question: str = Field(min_length=1, max_length=1000)

    @field_validator("question", mode="after")
    @classmethod
    def _strip_nonempty(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("Question must not be blank.")
        return stripped


class OrderContext(BaseModel):
    """Read-only authoritative order context returned internally by get_order_context."""

    order_id: UUID
    status: OrderStatus
    payment_status: PaymentStatus
    rider_id: UUID | None
    rider_online: bool | None
    last_seen: datetime | None
    eta_seconds: int | None
    eta_reason: str
    created_at: datetime
    updated_at: datetime
    accepted_at: datetime | None
    ready_at: datetime | None
    assigned_at: datetime | None
    picked_up_at: datetime | None
    delivered_at: datetime | None
    cancelled_at: datetime | None
    history_count: int
    pending_offer_active: bool
    pending_offer_expires_at: datetime | None
    dispatch_job_status: DispatchJobStatus | None
    dispatch_job_last_error: str | None
    dispatch_job_updated_at: datetime | None
    dispatch_job_attempts: int | None
    as_of: datetime


class SupportFacts(BaseModel):
    """Public grounded facts returned alongside a support answer for verification."""

    status: OrderStatus
    payment_status: PaymentStatus
    rider_assigned: bool
    rider_online: bool | None
    last_seen: datetime | None = None
    eta_seconds: int | None
    eta_reason: str
    waiting_seconds: int | None = None
    pending_offer_active: bool = False
    last_dispatch_error: str | None = None
    last_dispatch_updated_at: datetime | None = None
    diagnostic_is_stale: bool = False
    delay_promise_verified: bool = False


class SupportAskResponse(BaseModel):
    """Response payload for POST /api/support/ask."""

    order_id: UUID
    answer: str
    intent: SupportIntent
    delay_reason: DelayReason
    delay_detected: bool | None
    facts: SupportFacts
    source: Literal["groq_tool_call", "deterministic_fallback"]
    ai_used: bool
    as_of: datetime
