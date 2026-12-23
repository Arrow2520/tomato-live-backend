"""Order, status history, payment event, and durable dispatch job ORM models."""

import uuid
from datetime import datetime
from decimal import Decimal
from enum import StrEnum

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Double,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy import Enum as SAEnum
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base
from app.models.user import REDIS_GEO_MAX_LAT, REDIS_GEO_MIN_LAT, TimestampMixin


class OrderStatus(StrEnum):
    """Canonical order lifecycle states."""

    PLACED = "PLACED"
    ACCEPTED = "ACCEPTED"
    READY = "READY"
    PICKED_UP = "PICKED_UP"
    DELIVERED = "DELIVERED"
    CANCELLED = "CANCELLED"


class PaymentStatus(StrEnum):
    """Order payment confirmation states."""

    PENDING = "PENDING"
    SUCCEEDED = "SUCCEEDED"


class DispatchJobStatus(StrEnum):
    """Durable PostgreSQL dispatch queue job states."""

    PENDING = "PENDING"
    PROCESSING = "PROCESSING"
    COMPLETED = "COMPLETED"
    CANCELLED = "CANCELLED"


class OfferStatus(StrEnum):
    """Rider dispatch offer lifecycle states."""

    PENDING = "PENDING"
    ACCEPTED = "ACCEPTED"
    EXPIRED = "EXPIRED"
    CANCELLED = "CANCELLED"


_ORDER_STATUS_ENUM = SAEnum(OrderStatus, name="order_status", native_enum=True)
_PAYMENT_STATUS_ENUM = SAEnum(PaymentStatus, name="payment_status", native_enum=True)
_DISPATCH_JOB_STATUS_ENUM = SAEnum(
    DispatchJobStatus,
    name="dispatch_job_status",
    native_enum=True,
)
_OFFER_STATUS_ENUM = SAEnum(OfferStatus, name="offer_status", native_enum=True)


class Order(TimestampMixin, Base):
    """Authoritative order record with pickup snapshot and concurrency constraints."""

    __tablename__ = "orders"
    __table_args__ = (
        UniqueConstraint("customer_id", "idempotency_key", name="uq_orders_customer_idempotency"),
        CheckConstraint("total > 0", name="total_positive"),
        CheckConstraint(
            "length(btrim(idempotency_key)) > 0",
            name="idempotency_key_not_empty",
        ),
        CheckConstraint(
            f"pickup_lat >= {REDIS_GEO_MIN_LAT} AND pickup_lat <= {REDIS_GEO_MAX_LAT}",
            name="pickup_lat_range",
        ),
        CheckConstraint("pickup_lng >= -180.0 AND pickup_lng <= 180.0", name="pickup_lng_range"),
        CheckConstraint(
            f"delivery_lat >= {REDIS_GEO_MIN_LAT} AND delivery_lat <= {REDIS_GEO_MAX_LAT}",
            name="delivery_lat_range",
        ),
        CheckConstraint(
            "delivery_lng >= -180.0 AND delivery_lng <= 180.0",
            name="delivery_lng_range",
        ),
        CheckConstraint(
            "status NOT IN ('PICKED_UP', 'DELIVERED') OR rider_id IS NOT NULL",
            name="rider_required_for_transit",
        ),
        CheckConstraint(
            "status NOT IN ('ACCEPTED', 'READY', 'PICKED_UP', 'DELIVERED') "
            "OR payment_status = 'SUCCEEDED'",
            name="payment_required_for_progress",
        ),
        CheckConstraint(
            "batch_sequence IS NULL OR batch_sequence IN (1, 2)",
            name="batch_sequence_range",
        ),
        Index("ix_orders_customer_created", "customer_id", "created_at"),
        Index("ix_orders_restaurant_status_created", "restaurant_id", "status", "created_at"),
        Index("ix_orders_rider_status", "rider_id", "status"),
        Index("ix_orders_status_created", "status", "created_at"),
        Index(
            "ix_orders_batch_id",
            "batch_id",
            postgresql_where=text("batch_id IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    customer_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("customer_profiles.user_id", ondelete="RESTRICT"),
        nullable=False,
    )
    restaurant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("restaurant_profiles.user_id", ondelete="RESTRICT"),
        nullable=False,
    )
    rider_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("rider_profiles.user_id", ondelete="RESTRICT"),
        nullable=True,
    )
    status: Mapped[OrderStatus] = mapped_column(
        _ORDER_STATUS_ENUM,
        nullable=False,
        default=OrderStatus.PLACED,
    )
    payment_status: Mapped[PaymentStatus] = mapped_column(
        _PAYMENT_STATUS_ENUM,
        nullable=False,
        default=PaymentStatus.PENDING,
    )
    total: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    pickup_lat: Mapped[float] = mapped_column(Double, nullable=False)
    pickup_lng: Mapped[float] = mapped_column(Double, nullable=False)
    delivery_lat: Mapped[float] = mapped_column(Double, nullable=False)
    delivery_lng: Mapped[float] = mapped_column(Double, nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)

    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ready_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    assigned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    picked_up_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    batch_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    batch_sequence: Mapped[int | None] = mapped_column(Integer, nullable=True)

    status_history: Mapped[list["OrderStatusHistory"]] = relationship(
        back_populates="order",
        cascade="all, delete-orphan",
    )
    payment_events: Mapped[list["PaymentEvent"]] = relationship(
        back_populates="order",
    )
    dispatch_job: Mapped["DispatchJob | None"] = relationship(
        back_populates="order",
        uselist=False,
        cascade="all, delete-orphan",
    )
    offers: Mapped[list["Offer"]] = relationship(
        back_populates="order",
        cascade="all, delete-orphan",
        foreign_keys="Offer.order_id",
    )


class OrderStatusHistory(Base):
    """Immutable audit log of order status transitions."""

    __tablename__ = "order_status_history"
    __table_args__ = (Index("ix_order_status_history_order_created", "order_id", "created_at"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    order_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("orders.id", ondelete="CASCADE"),
        nullable=False,
    )
    previous_status: Mapped[OrderStatus | None] = mapped_column(_ORDER_STATUS_ENUM, nullable=True)
    new_status: Mapped[OrderStatus] = mapped_column(_ORDER_STATUS_ENUM, nullable=False)
    changed_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    order: Mapped[Order] = relationship(back_populates="status_history")


class PaymentEvent(Base):
    """Verified payment webhook event persisted for replay protection and auditing."""

    __tablename__ = "payment_events"
    __table_args__ = (
        CheckConstraint("amount > 0", name="amount_positive"),
        Index("ix_payment_events_order_id", "order_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    provider_event_id: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)
    order_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("orders.id", ondelete="RESTRICT"),
        nullable=False,
    )
    event_type: Mapped[str] = mapped_column(String(100), nullable=False)
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    signature_timestamp: Mapped[int] = mapped_column(BigInteger, nullable=False)
    processed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    order: Mapped[Order] = relationship(back_populates="payment_events")


class DispatchJob(TimestampMixin, Base):
    """Durable PostgreSQL-backed dispatch queue entry (one job per order).

    Future dispatch workers (Phase 4) claim due jobs inside short transactions using
    SELECT ... FOR UPDATE SKIP LOCKED and recoverable lease tokens/expirations.
    """

    __tablename__ = "dispatch_jobs"
    __table_args__ = (
        CheckConstraint("attempts >= 0", name="attempts_non_negative"),
        Index("ix_dispatch_jobs_status_run_at", "status", "run_at"),
        Index("ix_dispatch_jobs_status_lease_expires", "status", "lease_expires_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    order_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("orders.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    status: Mapped[DispatchJobStatus] = mapped_column(
        _DISPATCH_JOB_STATUS_ENUM,
        nullable=False,
        default=DispatchJobStatus.PENDING,
    )
    run_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    attempts: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    lease_token: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)

    order: Mapped[Order] = relationship(back_populates="dispatch_job")


class Offer(Base):
    """Durable rider dispatch offer with partial unique constraints per order."""

    __tablename__ = "offers"
    __table_args__ = (
        CheckConstraint("distance_km >= 0", name="distance_non_negative"),
        CheckConstraint("expires_at > created_at", name="expires_after_created"),
        CheckConstraint(
            "batch_sequence IS NULL OR batch_sequence IN (1, 2)",
            name="batch_sequence_range",
        ),
        CheckConstraint(
            "batch_existing_sequence IS NULL OR batch_existing_sequence IN (1, 2)",
            name="batch_existing_sequence_range",
        ),
        CheckConstraint(
            "estimated_route_km IS NULL OR estimated_route_km >= 0",
            name="estimated_route_non_negative",
        ),
        CheckConstraint(
            "estimated_detour_km IS NULL OR estimated_detour_km >= 0",
            name="estimated_detour_non_negative",
        ),
        CheckConstraint(
            "surge_ratio IS NULL OR surge_ratio >= 0",
            name="surge_ratio_non_negative",
        ),
        CheckConstraint(
            "surge_priority_boost IS NULL OR surge_priority_boost >= 0",
            name="surge_boost_non_negative",
        ),
        Index(
            "uq_offers_one_pending_per_order",
            "order_id",
            unique=True,
            postgresql_where=text("status = 'PENDING'"),
        ),
        Index(
            "uq_offers_one_accepted_per_order",
            "order_id",
            unique=True,
            postgresql_where=text("status = 'ACCEPTED'"),
        ),
        Index("ix_offers_rider_status_expires", "rider_id", "status", "expires_at"),
        Index("ix_offers_order_created", "order_id", "created_at"),
        Index(
            "ix_offers_pending_expires",
            "status",
            "expires_at",
            postgresql_where=text("status = 'PENDING'"),
        ),
        Index(
            "ix_offers_batched_with_order",
            "batched_with_order_id",
            postgresql_where=text("batched_with_order_id IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    order_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("orders.id", ondelete="CASCADE"),
        nullable=False,
    )
    rider_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("rider_profiles.user_id", ondelete="RESTRICT"),
        nullable=False,
    )
    status: Mapped[OfferStatus] = mapped_column(
        _OFFER_STATUS_ENUM,
        nullable=False,
        default=OfferStatus.PENDING,
    )
    distance_km: Mapped[float] = mapped_column(Double, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expired_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    is_batched: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    batched_with_order_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("orders.id", ondelete="SET NULL"),
        nullable=True,
    )
    batch_sequence: Mapped[int | None] = mapped_column(Integer, nullable=True)
    batch_existing_sequence: Mapped[int | None] = mapped_column(Integer, nullable=True)
    estimated_route_km: Mapped[float | None] = mapped_column(Double, nullable=True)
    estimated_detour_km: Mapped[float | None] = mapped_column(Double, nullable=True)
    surge_ratio: Mapped[float | None] = mapped_column(Double, nullable=True)
    surge_priority_boost: Mapped[float | None] = mapped_column(Double, nullable=True)

    order: Mapped[Order] = relationship(back_populates="offers", foreign_keys=[order_id])
