"""Pydantic schema for live order tracking snapshots."""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel

from app.models.order import OrderStatus, PaymentStatus


class TrackingSnapshot(BaseModel):
    """Authoritative order + live rider tracking snapshot emitted over SSE and reused by AI."""

    order_id: UUID
    status: OrderStatus
    payment_status: PaymentStatus
    rider_id: UUID | None
    lat: float | None
    lng: float | None
    rider_online: bool | None
    last_seen: datetime | None
    eta_seconds: int | None
    eta_reason: str
    updated_at: datetime
    timestamp: datetime
    is_batched: bool = False
    batch_sequence: int | None = None
