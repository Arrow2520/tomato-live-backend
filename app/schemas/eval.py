"""Evaluation actor provisioning request and response schemas."""

from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.models.user import REDIS_GEO_MAX_LAT, REDIS_GEO_MIN_LAT

# Upper bounds comfortably exceed the automated evaluation load (100 riders / 300 orders)
# while preventing accidental unbounded resource allocation.
MAX_EVAL_RIDERS = 500
MAX_EVAL_RESTAURANTS = 200
MAX_EVAL_CUSTOMERS = 1000
MAX_EVAL_RIDER_CAPACITY = 20


class GeoPoint(BaseModel):
    """Geographic coordinate constrained to Redis GEO index bounds."""

    model_config = ConfigDict(extra="forbid")

    lat: float = Field(ge=REDIS_GEO_MIN_LAT, le=REDIS_GEO_MAX_LAT)
    lng: float = Field(ge=-180.0, le=180.0)


class EvalActorsRequest(BaseModel):
    """Request contract for POST /api/eval/actors."""

    model_config = ConfigDict(extra="forbid")

    riders: int = Field(ge=0, le=MAX_EVAL_RIDERS)
    restaurants: int = Field(ge=0, le=MAX_EVAL_RESTAURANTS)
    customers: int = Field(ge=0, le=MAX_EVAL_CUSTOMERS)
    near: GeoPoint
    rider_capacity: int = Field(gt=0, le=MAX_EVAL_RIDER_CAPACITY)


class EvalRiderActor(BaseModel):
    """Provisioned rider actor returned to the automated evaluator."""

    id: UUID
    token: str
    capacity: int


class EvalActor(BaseModel):
    """Provisioned restaurant or customer actor returned to the automated evaluator."""

    id: UUID
    token: str


class EvalActorsResponse(BaseModel):
    """Exact response contract for POST /api/eval/actors."""

    riders: list[EvalRiderActor]
    restaurants: list[EvalActor]
    customers: list[EvalActor]
