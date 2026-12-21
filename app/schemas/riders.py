"""Pydantic schemas for rider location updates and offer listing."""

import math
from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models.user import REDIS_GEO_MAX_LAT, REDIS_GEO_MIN_LAT


class RiderLocationUpdateRequest(BaseModel):
    """Payload for POST /api/riders/{id}/location."""

    model_config = ConfigDict(extra="forbid")

    lat: float = Field(ge=REDIS_GEO_MIN_LAT, le=REDIS_GEO_MAX_LAT)
    lng: float = Field(ge=-180.0, le=180.0)

    @field_validator("lat", "lng")
    @classmethod
    def _ensure_finite(cls, value: float) -> float:
        if not math.isfinite(value):
            raise ValueError("Coordinate must be a finite number.")
        return value


class RiderLocationUpdateResponse(BaseModel):
    """Acknowledgement returned after refreshing rider location and online presence."""

    rider_id: UUID
    lat: float
    lng: float
    last_seen: datetime
    online_ttl_seconds: int


class RiderOfferItem(BaseModel):
    """Single pending offer returned by GET /api/riders/{id}/offers."""

    offer_id: UUID
    order_id: UUID


class RiderOffersResponse(BaseModel):
    """Exact response contract for GET /api/riders/{id}/offers."""

    offers: list[RiderOfferItem]
