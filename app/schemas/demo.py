"""Pydantic schemas for the gated interactive demo simulation controller."""

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

DemoPresetName = Literal["quick", "standard", "stress"]
DemoRunStatus = Literal["starting", "running", "stopping", "completed", "failed", "cancelled"]


class DemoPresetInfo(BaseModel):
    """Public metadata describing an allowed simulation preset."""

    name: DemoPresetName
    label: str
    description: str
    riders: int
    orders: int
    restaurants: int
    customers: int
    rider_capacity: int
    arrival_window_seconds: float
    ping_interval_seconds: float
    timeout_seconds: float
    sla_window_seconds: float


class DemoConfigResponse(BaseModel):
    """Public non-secret capabilities of the demo controller."""

    enabled: bool = True
    default_preset: DemoPresetName
    max_concurrent_runs: int
    presets: list[DemoPresetInfo]


class DemoRunCreateRequest(BaseModel):
    """Strict preset-only launch payload (no URLs, secrets, or shell commands)."""

    model_config = ConfigDict(extra="forbid")

    preset: DemoPresetName = "quick"
    seed: int = Field(default=42, ge=0, le=2_147_483_647)


class DemoRunCreateResponse(BaseModel):
    """Launch acknowledgement including scoped run-access token (returned once)."""

    run_id: str
    run_token: str
    preset: DemoPresetName
    status: DemoRunStatus
    created_at: datetime
    riders: int
    orders: int
    restaurants: int
    customers: int
    rider_capacity: int


class DemoOrderSummary(BaseModel):
    """Live non-secret snapshot of a synthetic order in a demo run."""

    order_id: str
    restaurant_id: str
    customer_id: str
    rider_id: str | None = None
    total: float
    status: str
    payment_status: str
    pickup_lat: float
    pickup_lng: float
    delivery_lat: float
    delivery_lng: float
    batch_id: str | None = None
    batch_sequence: int | None = None
    ready_to_assign_ms: float | None = None
    timeline: list[dict[str, str]] = Field(default_factory=list)


class DemoRiderSummary(BaseModel):
    """Live non-secret snapshot of a synthetic rider in a demo run."""

    rider_id: str
    lat: float
    lng: float
    capacity: int
    active_order_count: int = 0
    online: bool = True
    last_seen: str | None = None


class DemoBatchSurgeStats(BaseModel):
    """Read-only run-scoped batching and surge observability from PostgreSQL."""

    batched_offers_total: int = 0
    batched_offers_accepted: int = 0
    distinct_batch_ids: int = 0
    avg_route_km: float | None = None
    avg_detour_km: float | None = None
    surge_boosted_offers: int = 0
    max_surge_ratio: float | None = None
    max_surge_boost: float | None = None


class DemoRunStatusResponse(BaseModel):
    """Authoritative live/completed snapshot for a single isolated demo run."""

    run_id: str
    preset: DemoPresetName
    status: DemoRunStatus
    created_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    elapsed_seconds: float
    counters: dict[str, Any]
    orders: list[DemoOrderSummary]
    riders: list[DemoRiderSummary]
    recent_events: list[dict[str, Any]]
    audit_latest: dict[str, Any] | None = None
    batch_surge: DemoBatchSurgeStats | None = None
    result: dict[str, Any] | None = None
    error_message: str | None = None


class DemoStopResponse(BaseModel):
    """Cancellation request acknowledgement."""

    run_id: str
    status: DemoRunStatus


class DemoSupportRequest(BaseModel):
    """Customer support question scoped to a single demo run's order."""

    model_config = ConfigDict(extra="forbid")

    question: str = Field(min_length=1, max_length=500)


class DemoOrderRef(BaseModel):
    """Validated UUID handle helper."""

    order_id: UUID
