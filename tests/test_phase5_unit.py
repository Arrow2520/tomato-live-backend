"""Unit tests for Phase 5 ETA calculation, configuration defaults, and OpenAPI schema."""

from uuid import uuid4

import httpx
import pytest
from pydantic import ValidationError

from app.config import Settings
from app.models.order import OrderStatus
from app.services.eta_service import estimate_order_eta, haversine_km


def test_phase5_config_defaults_and_validation() -> None:
    s = Settings(_env_file=None)  # type: ignore[call-arg]
    assert s.eta_average_speed_kmh == 20.0
    assert s.eta_road_distance_factor == 1.3
    assert s.eta_pickup_buffer_seconds == 120
    assert s.sse_heartbeat_seconds == 15.0
    assert s.tracking_reconcile_interval_seconds == 5.0

    with pytest.raises(ValidationError):
        Settings(_env_file=None, eta_average_speed_kmh=0)  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        Settings(_env_file=None, eta_road_distance_factor=0.9)  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        Settings(_env_file=None, eta_pickup_buffer_seconds=-1)  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        Settings(_env_file=None, eta_average_speed_kmh=float("inf"))  # type: ignore[call-arg]


def test_haversine_distance_correctness() -> None:
    assert haversine_km(22.5726, 88.3639, 22.5726, 88.3639) == 0.0

    # 1 degree of latitude is ~111.195 km.
    one_deg = haversine_km(22.0, 88.0, 23.0, 88.0)
    assert 111.0 < one_deg < 111.4

    with pytest.raises(ValueError):
        haversine_km(91.0, 88.0, 22.0, 88.0)
    with pytest.raises(ValueError):
        haversine_km(22.0, float("nan"), 22.0, 88.0)


def test_eta_for_all_order_states_and_movement() -> None:
    rid = uuid4()
    pickup = (22.5726, 88.3639)
    delivery = (22.5926, 88.3639)  # ~2.22 km north

    assert estimate_order_eta(
        status=OrderStatus.PLACED,
        rider_id=None,
        rider_online=None,
        rider_lat=None,
        rider_lng=None,
        pickup_lat=pickup[0],
        pickup_lng=pickup[1],
        delivery_lat=delivery[0],
        delivery_lng=delivery[1],
    ) == (None, "AWAITING_PREPARATION")

    assert estimate_order_eta(
        status=OrderStatus.ACCEPTED,
        rider_id=None,
        rider_online=None,
        rider_lat=None,
        rider_lng=None,
        pickup_lat=pickup[0],
        pickup_lng=pickup[1],
        delivery_lat=delivery[0],
        delivery_lng=delivery[1],
    ) == (None, "AWAITING_PREPARATION")

    assert estimate_order_eta(
        status=OrderStatus.READY,
        rider_id=None,
        rider_online=None,
        rider_lat=None,
        rider_lng=None,
        pickup_lat=pickup[0],
        pickup_lng=pickup[1],
        delivery_lat=delivery[0],
        delivery_lng=delivery[1],
    ) == (None, "AWAITING_RIDER")

    assert estimate_order_eta(
        status=OrderStatus.PICKED_UP,
        rider_id=rid,
        rider_online=False,
        rider_lat=pickup[0],
        rider_lng=pickup[1],
        pickup_lat=pickup[0],
        pickup_lng=pickup[1],
        delivery_lat=delivery[0],
        delivery_lng=delivery[1],
    ) == (None, "RIDER_OFFLINE")

    assert estimate_order_eta(
        status=OrderStatus.PICKED_UP,
        rider_id=rid,
        rider_online=True,
        rider_lat=None,
        rider_lng=None,
        pickup_lat=pickup[0],
        pickup_lng=pickup[1],
        delivery_lat=delivery[0],
        delivery_lng=delivery[1],
    ) == (None, "LOCATION_UNAVAILABLE")

    # READY with assigned online rider includes pickup buffer + both legs.
    ready_eta, ready_reason = estimate_order_eta(
        status=OrderStatus.READY,
        rider_id=rid,
        rider_online=True,
        rider_lat=22.5626,
        rider_lng=88.3639,
        pickup_lat=pickup[0],
        pickup_lng=pickup[1],
        delivery_lat=delivery[0],
        delivery_lng=delivery[1],
    )
    assert ready_reason == "ESTIMATED"
    assert ready_eta is not None and ready_eta > 120

    # PICKED_UP excludes pickup buffer and decreases as rider approaches destination.
    eta_far, _ = estimate_order_eta(
        status=OrderStatus.PICKED_UP,
        rider_id=rid,
        rider_online=True,
        rider_lat=22.5726,
        rider_lng=88.3639,
        pickup_lat=pickup[0],
        pickup_lng=pickup[1],
        delivery_lat=delivery[0],
        delivery_lng=delivery[1],
    )
    eta_mid, _ = estimate_order_eta(
        status=OrderStatus.PICKED_UP,
        rider_id=rid,
        rider_online=True,
        rider_lat=22.5826,
        rider_lng=88.3639,
        pickup_lat=pickup[0],
        pickup_lng=pickup[1],
        delivery_lat=delivery[0],
        delivery_lng=delivery[1],
    )
    eta_arrived, _ = estimate_order_eta(
        status=OrderStatus.PICKED_UP,
        rider_id=rid,
        rider_online=True,
        rider_lat=delivery[0],
        rider_lng=delivery[1],
        pickup_lat=pickup[0],
        pickup_lng=pickup[1],
        delivery_lat=delivery[0],
        delivery_lng=delivery[1],
    )
    assert eta_far is not None and eta_mid is not None and eta_arrived is not None
    assert ready_eta > eta_far > eta_mid > eta_arrived == 0

    assert estimate_order_eta(
        status=OrderStatus.DELIVERED,
        rider_id=rid,
        rider_online=False,
        rider_lat=None,
        rider_lng=None,
        pickup_lat=pickup[0],
        pickup_lng=pickup[1],
        delivery_lat=delivery[0],
        delivery_lng=delivery[1],
    ) == (0, "DELIVERED")

    assert estimate_order_eta(
        status=OrderStatus.CANCELLED,
        rider_id=None,
        rider_online=None,
        rider_lat=None,
        rider_lng=None,
        pickup_lat=pickup[0],
        pickup_lng=pickup[1],
        delivery_lat=delivery[0],
        delivery_lng=delivery[1],
    ) == (None, "ORDER_CANCELLED")


async def test_openapi_exposes_tracking_route(client: httpx.AsyncClient) -> None:
    resp = await client.get("/openapi.json")
    assert resp.status_code == 200
    assert "/api/orders/{order_id}/track" in resp.json()["paths"]
