"""Unit tests for Phase 4 defaults, schemas, and OpenAPI exposure."""

import httpx
import pytest
from pydantic import ValidationError

from app.config import Settings
from app.schemas.riders import RiderLocationUpdateRequest


def test_phase4_production_defaults() -> None:
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    assert settings.dispatch_radius_km == 5.0
    assert settings.offer_expiry_seconds == 30
    assert settings.rider_offline_timeout_seconds == 60
    assert settings.offer_retry_cooldown_seconds == 60
    assert settings.dispatch_worker_concurrency == 8


def test_rider_location_request_validation() -> None:
    valid = RiderLocationUpdateRequest(lat=22.5726, lng=88.3639)
    assert valid.lat == 22.5726
    assert valid.lng == 88.3639

    for bad in (
        {"lat": 85.1, "lng": 88.0},
        {"lat": -85.1, "lng": 88.0},
        {"lat": 22.5, "lng": 180.1},
        {"lat": float("nan"), "lng": 88.0},
        {"lat": 22.5, "lng": float("inf")},
        {"lat": 22.5, "lng": 88.0, "extra": 1},
    ):
        with pytest.raises(ValidationError):
            RiderLocationUpdateRequest.model_validate(bad)


async def test_openapi_exposes_phase4_routes(client: httpx.AsyncClient) -> None:
    response = await client.get("/openapi.json")
    assert response.status_code == 200
    paths = response.json()["paths"]
    for path in (
        "/api/riders/{rider_id}/location",
        "/api/riders/{rider_id}/offers",
        "/api/riders/{rider_id}/offers/{offer_id}/accept",
    ):
        assert path in paths
