"""User and actor profile SQLAlchemy 2.0 ORM models."""

import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Double,
    ForeignKey,
    Integer,
    String,
    Text,
    func,
    text,
)
from sqlalchemy import (
    Enum as SAEnum,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base

REDIS_GEO_MIN_LAT = -85.05112878
REDIS_GEO_MAX_LAT = 85.05112878


class UserRole(StrEnum):
    """Canonical user roles used across DB, JWT claims, and API responses."""

    CUSTOMER = "CUSTOMER"
    RESTAURANT = "RESTAURANT"
    RIDER = "RIDER"
    ADMIN = "ADMIN"


class TimestampMixin:
    """UTC creation and modification timestamps."""

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class User(TimestampMixin, Base):
    """Authoritative user account record shared across all actor roles."""

    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint(
            "email = lower(btrim(email)) AND length(email) > 0",
            name="email_normalized",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    email: Mapped[str] = mapped_column(
        String(320),
        nullable=False,
        unique=True,
    )
    password_hash: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )
    role: Mapped[UserRole] = mapped_column(
        SAEnum(UserRole, name="user_role", native_enum=True),
        nullable=False,
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default=text("true"),
    )

    restaurant_profile: Mapped["RestaurantProfile | None"] = relationship(
        back_populates="user",
        uselist=False,
        cascade="all, delete-orphan",
    )
    rider_profile: Mapped["RiderProfile | None"] = relationship(
        back_populates="user",
        uselist=False,
        cascade="all, delete-orphan",
    )
    customer_profile: Mapped["CustomerProfile | None"] = relationship(
        back_populates="user",
        uselist=False,
        cascade="all, delete-orphan",
    )


class RestaurantProfile(TimestampMixin, Base):
    """Restaurant profile sharing its primary key with users.id."""

    __tablename__ = "restaurant_profiles"
    __table_args__ = (
        CheckConstraint("length(btrim(name)) > 0", name="name_not_empty"),
        CheckConstraint(
            f"lat >= {REDIS_GEO_MIN_LAT} AND lat <= {REDIS_GEO_MAX_LAT}",
            name="lat_range",
        ),
        CheckConstraint("lng >= -180.0 AND lng <= 180.0", name="lng_range"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    lat: Mapped[float] = mapped_column(Double, nullable=False)
    lng: Mapped[float] = mapped_column(Double, nullable=False)

    user: Mapped[User] = relationship(back_populates="restaurant_profile")


class RiderProfile(TimestampMixin, Base):
    """Rider profile sharing its primary key with users.id.

    Live coordinates and presence belong in Redis, and active capacity is derived
    from authoritative assignment/offer rows in later dispatch phases.
    """

    __tablename__ = "rider_profiles"
    __table_args__ = (CheckConstraint("capacity > 0", name="capacity_positive"),)

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    capacity: Mapped[int] = mapped_column(Integer, nullable=False)

    user: Mapped[User] = relationship(back_populates="rider_profile")


class CustomerProfile(TimestampMixin, Base):
    """Customer profile sharing its primary key with users.id."""

    __tablename__ = "customer_profiles"
    __table_args__ = (
        CheckConstraint(
            f"default_lat IS NULL OR "
            f"(default_lat >= {REDIS_GEO_MIN_LAT} AND default_lat <= {REDIS_GEO_MAX_LAT})",
            name="default_lat_range",
        ),
        CheckConstraint(
            "default_lng IS NULL OR (default_lng >= -180.0 AND default_lng <= 180.0)",
            name="default_lng_range",
        ),
        CheckConstraint(
            "(default_lat IS NULL) = (default_lng IS NULL)",
            name="default_coords_paired",
        ),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    default_lat: Mapped[float | None] = mapped_column(Double, nullable=True)
    default_lng: Mapped[float | None] = mapped_column(Double, nullable=True)

    user: Mapped[User] = relationship(back_populates="customer_profile")
