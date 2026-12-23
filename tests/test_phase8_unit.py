"""Unit tests for Phase 8 route-compatible batching, route-aware ETA, and surge dispatch."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from pydantic import ValidationError
from redis.exceptions import ConnectionError as RedisConnectionError

from app.config import Settings
from app.models.order import OrderStatus
from app.repositories.dispatch_repository import DueDispatchCandidate
from app.services.batching_service import BatchOrderPoint, evaluate_two_order_batch
from app.services.eta_service import estimate_batched_second_stop_eta, estimate_order_eta
from app.services.surge_service import (
    compute_surge_boost,
    grid_cell,
    safe_score_due_dispatch_candidates,
    score_due_dispatch_candidates,
)


def _batch_settings(**overrides) -> Settings:
    defaults = {
        "_env_file": None,
        "enable_route_batching": True,
        "batch_require_same_restaurant": True,
        "batch_max_pickup_distance_km": 0.2,
        "batch_max_dropoff_distance_km": 2.0,
        "batch_max_extra_distance_km": 1.5,
        "batch_max_detour_ratio": 1.35,
        "batch_max_orders_per_batch": 2,
        "eta_road_distance_factor": 1.3,
        "eta_average_speed_kmh": 20.0,
        "eta_pickup_buffer_seconds": 120,
    }
    defaults.update(overrides)
    return Settings(**defaults)  # type: ignore[arg-type]


def test_phase8_feature_flags_default_to_false_and_validate() -> None:
    s = Settings(_env_file=None)  # type: ignore[call-arg]
    assert s.enable_route_batching is False
    assert s.enable_surge_aware_dispatch is False
    assert s.batch_max_orders_per_batch == 2
    assert s.batch_max_detour_ratio >= 1.0
    assert s.surge_demand_supply_threshold > 0
    assert s.surge_max_priority_boost >= 0

    with pytest.raises(ValidationError):
        Settings(_env_file=None, batch_max_orders_per_batch=3)  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        Settings(_env_file=None, batch_max_detour_ratio=0.9)  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        Settings(_env_file=None, surge_demand_supply_threshold=0)  # type: ignore[call-arg]


def test_compatible_same_restaurant_batch_and_stop_sequence() -> None:
    settings = _batch_settings()
    rest_id = uuid4()
    # Pickup at (22.5726, 88.3639).
    # Candidate is closer (north ~0.6km), existing is further along same corridor (~1.2km).
    existing = BatchOrderPoint(
        order_id=uuid4(),
        restaurant_id=rest_id,
        status=OrderStatus.READY,
        pickup_lat=22.5726,
        pickup_lng=88.3639,
        delivery_lat=22.5834,
        delivery_lng=88.3639,
    )
    candidate = BatchOrderPoint(
        order_id=uuid4(),
        restaurant_id=rest_id,
        status=OrderStatus.READY,
        pickup_lat=22.5726,
        pickup_lng=88.3639,
        delivery_lat=22.5780,
        delivery_lng=88.3639,
    )

    ev = evaluate_two_order_batch(
        existing=existing,
        candidate=candidate,
        rider_capacity=2,
        rider_lat=22.5720,
        rider_lng=88.3639,
        existing_load_count=1,
        settings=settings,
    )
    assert ev.compatible is True
    assert ev.rejection_reason is None
    # Shorter combined route stops at closer candidate FIRST, then existing!
    assert ev.candidate_sequence == 1
    assert ev.existing_sequence == 2
    assert ev.combined_route_km is not None
    assert ev.extra_distance_km is not None
    assert ev.extra_distance_km == 0.0
    assert ev.route_savings_km is not None and ev.route_savings_km > 0.5


def test_incompatible_batches_rejected_with_clear_reasons() -> None:
    settings = _batch_settings()
    rest_id = uuid4()
    base = BatchOrderPoint(
        order_id=uuid4(),
        restaurant_id=rest_id,
        status=OrderStatus.READY,
        pickup_lat=22.5726,
        pickup_lng=88.3639,
        delivery_lat=22.5830,
        delivery_lng=88.3639,
    )
    good_cand = BatchOrderPoint(
        order_id=uuid4(),
        restaurant_id=rest_id,
        status=OrderStatus.READY,
        pickup_lat=22.5726,
        pickup_lng=88.3639,
        delivery_lat=22.5800,
        delivery_lng=88.3639,
    )

    # Capacity 1 rider never receives a batch.
    ev_cap = evaluate_two_order_batch(
        existing=base, candidate=good_cand, rider_capacity=1, settings=settings
    )
    assert ev_cap.compatible is False
    assert ev_cap.rejection_reason == "rider_capacity_too_low"

    # Never form a 3-order batch.
    ev_full = evaluate_two_order_batch(
        existing=base,
        candidate=good_cand,
        rider_capacity=3,
        existing_load_count=2,
        settings=settings,
    )
    assert ev_full.compatible is False
    assert ev_full.rejection_reason == "max_batch_size_exceeded"

    # Already PICKED_UP existing order cannot accept a new batch partner.
    picked_up = replace(base, status=OrderStatus.PICKED_UP)
    ev_pu = evaluate_two_order_batch(
        existing=picked_up, candidate=good_cand, rider_capacity=2, settings=settings
    )
    assert ev_pu.compatible is False
    assert ev_pu.rejection_reason == "existing_order_not_batchable_status"

    # Already batched existing order rejects a 3rd order unless paired partner.
    batched = replace(base, batch_id=uuid4())
    ev_3rd = evaluate_two_order_batch(
        existing=batched, candidate=good_cand, rider_capacity=2, settings=settings
    )
    assert ev_3rd.compatible is False
    assert ev_3rd.rejection_reason == "existing_order_already_batched"

    ev_partner = evaluate_two_order_batch(
        existing=batched,
        candidate=good_cand,
        rider_capacity=2,
        allow_existing_batch_partner=True,
        settings=settings,
    )
    assert ev_partner.compatible is True

    # Different restaurant rejected by conservative default.
    other_rest = replace(good_cand, restaurant_id=uuid4())
    ev_rest = evaluate_two_order_batch(
        existing=base, candidate=other_rest, rider_capacity=2, settings=settings
    )
    assert ev_rest.compatible is False
    assert ev_rest.rejection_reason == "different_restaurant"

    # Opposite direction / far dropoff rejected.
    far_drop = replace(good_cand, delivery_lat=22.5400, delivery_lng=88.4000)
    ev_far = evaluate_two_order_batch(
        existing=base, candidate=far_drop, rider_capacity=2, settings=settings
    )
    assert ev_far.compatible is False
    assert ev_far.rejection_reason == "dropoff_too_far"

    # Opposite side of pickup triggers detour_distance_exceeded under default 1.5km cap...
    detour_cand = replace(good_cand, delivery_lat=22.5640, delivery_lng=88.3639)
    ev_detour_dist = evaluate_two_order_batch(
        existing=base,
        candidate=detour_cand,
        rider_capacity=2,
        settings=_batch_settings(batch_max_dropoff_distance_km=5.0, batch_max_detour_ratio=1.2),
    )
    assert ev_detour_dist.compatible is False
    assert ev_detour_dist.rejection_reason == "detour_distance_exceeded"

    # ...and triggers detour_ratio_exceeded when the extra-distance cap is relaxed.
    ev_detour_ratio = evaluate_two_order_batch(
        existing=base,
        candidate=detour_cand,
        rider_capacity=2,
        settings=_batch_settings(
            batch_max_dropoff_distance_km=5.0,
            batch_max_extra_distance_km=5.0,
            batch_max_detour_ratio=1.2,
        ),
    )
    assert ev_detour_ratio.compatible is False
    assert ev_detour_ratio.rejection_reason == "detour_ratio_exceeded"


def test_route_aware_eta_includes_preceding_stop_and_handoff() -> None:
    rider_id = uuid4()
    solo_eta, solo_reason = estimate_order_eta(
        status=OrderStatus.READY,
        rider_id=rider_id,
        rider_online=True,
        rider_lat=22.5720,
        rider_lng=88.3639,
        pickup_lat=22.5726,
        pickup_lng=88.3639,
        delivery_lat=22.5834,
        delivery_lng=88.3639,
    )
    batched_eta, batched_reason = estimate_batched_second_stop_eta(
        status=OrderStatus.READY,
        rider_online=True,
        rider_lat=22.5720,
        rider_lng=88.3639,
        pickup_lat=22.5726,
        pickup_lng=88.3639,
        first_stop_lat=22.5780,
        first_stop_lng=88.3700,
        first_stop_status=OrderStatus.READY,
        delivery_lat=22.5834,
        delivery_lng=88.3639,
    )
    assert solo_reason == "ESTIMATED"
    assert batched_reason == "ESTIMATED_BATCHED"
    assert solo_eta is not None and batched_eta is not None
    assert batched_eta > solo_eta

    # Offline rider still produces RIDER_OFFLINE.
    off_eta, off_reason = estimate_batched_second_stop_eta(
        status=OrderStatus.PICKED_UP,
        rider_online=False,
        rider_lat=22.5720,
        rider_lng=88.3639,
        pickup_lat=22.5726,
        pickup_lng=88.3639,
        first_stop_lat=22.5780,
        first_stop_lng=88.3639,
        first_stop_status=OrderStatus.PICKED_UP,
        delivery_lat=22.5834,
        delivery_lng=88.3639,
    )
    assert off_eta is None
    assert off_reason == "RIDER_OFFLINE"


def test_surge_boost_computation_and_zero_supply() -> None:
    # Below threshold -> no boost.
    ratio, boost, zero = compute_surge_boost(
        demand=2, available_supply=2, threshold=1.5, max_priority_boost=30.0
    )
    assert ratio == 1.0
    assert boost == 0.0
    assert zero is False

    # High demand / low supply -> bounded positive boost.
    ratio, boost, zero = compute_surge_boost(
        demand=6, available_supply=2, threshold=1.5, max_priority_boost=30.0
    )
    assert ratio == 3.0
    assert boost == 30.0
    assert zero is False

    # Zero supply -> bounded ratio, flagged zero_supply=True, never divides by zero.
    ratio, boost, zero = compute_surge_boost(
        demand=5, available_supply=0, threshold=1.5, max_priority_boost=30.0
    )
    assert ratio == 5.0
    assert boost == 30.0
    assert zero is True


async def test_surge_scoring_prioritizes_hotspot_without_starving_old_orders() -> None:
    now = datetime.now(tz=UTC)
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        enable_surge_aware_dispatch=True,
        surge_demand_supply_threshold=1.5,
        surge_max_priority_boost=20.0,
        surge_grid_size_deg=0.01,
    )
    hot_cell = grid_cell(22.5726, 88.3639, 0.01)
    calm_cell = grid_cell(22.6526, 88.4539, 0.01)

    c_calm_new = DueDispatchCandidate(
        job_id=uuid4(),
        order_id=uuid4(),
        run_at=now - timedelta(seconds=2),
        created_at=now - timedelta(seconds=2),
        ready_at=now - timedelta(seconds=2),
        pickup_lat=22.6526,
        pickup_lng=88.4539,
    )
    c_hot_new = DueDispatchCandidate(
        job_id=uuid4(),
        order_id=uuid4(),
        run_at=now - timedelta(seconds=1),
        created_at=now - timedelta(seconds=1),
        ready_at=now - timedelta(seconds=1),
        pickup_lat=22.5726,
        pickup_lng=88.3639,
    )
    c_calm_old = DueDispatchCandidate(
        job_id=uuid4(),
        order_id=uuid4(),
        run_at=now - timedelta(seconds=35),
        created_at=now - timedelta(seconds=35),
        ready_at=now - timedelta(seconds=35),
        pickup_lat=22.6526,
        pickup_lng=88.4539,
    )

    rider_id = uuid4()
    with (
        patch(
            "app.services.surge_service.get_local_demand_counts",
            AsyncMock(return_value={hot_cell: 10, calm_cell: 2}),
        ),
        patch(
            "app.services.surge_service.find_nearby_online_riders",
            AsyncMock(return_value=[(rider_id, 0.5)]),
        ),
        patch(
            "app.services.surge_service.get_candidate_snapshots",
            AsyncMock(return_value={rider_id: type("S", (), {"capacity": 2, "used_capacity": 0})}),
        ),
    ):
        decisions = await score_due_dispatch_candidates(
            AsyncMock(),
            AsyncMock(),
            candidates=[c_calm_new, c_hot_new, c_calm_old],
            db_now=now,
            settings=settings,
        )

    ordered_ids = [d.order_id for d in decisions]
    # Old calm order (wait=35s, boost=0 -> 35) MUST beat new hot order (wait=1s, boost=20 -> 21)
    # which MUST beat new calm order (wait=2s, boost=0 -> 2).
    assert ordered_ids == [c_calm_old.order_id, c_hot_new.order_id, c_calm_new.order_id]


async def test_surge_scoring_falls_back_safely_on_redis_failure() -> None:
    now = datetime.now(tz=UTC)
    settings = Settings(_env_file=None, enable_surge_aware_dispatch=True)  # type: ignore[call-arg]
    cand = DueDispatchCandidate(
        job_id=uuid4(),
        order_id=uuid4(),
        run_at=now,
        created_at=now,
        ready_at=now,
        pickup_lat=22.5726,
        pickup_lng=88.3639,
    )
    with (
        patch("app.services.surge_service.get_local_demand_counts", AsyncMock(return_value={})),
        patch(
            "app.services.surge_service.find_nearby_online_riders",
            AsyncMock(side_effect=RedisConnectionError("redis unavailable")),
        ),
    ):
        res = await safe_score_due_dispatch_candidates(
            AsyncMock(),
            AsyncMock(),
            candidates=[cand],
            db_now=now,
            settings=settings,
        )
    assert res is None
