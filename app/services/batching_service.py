"""Pure route-compatible two-order batching policy and stop permutation optimizer.

Evaluates whether a candidate READY order can safely be paired with a rider's
single existing READY order without external mapping APIs. Uses Haversine
distance scaled by the existing `eta_road_distance_factor`.

Zero database or Redis I/O lives in this module so it is deterministic and
exhaustively unit-testable.
"""

from dataclasses import dataclass
from uuid import UUID

from app.config import Settings
from app.models.order import OrderStatus
from app.services.eta_service import haversine_km


@dataclass(frozen=True, slots=True)
class BatchOrderPoint:
    """Minimal geometric and lifecycle snapshot needed to evaluate batching."""

    order_id: UUID
    restaurant_id: UUID
    status: OrderStatus
    pickup_lat: float
    pickup_lng: float
    delivery_lat: float
    delivery_lng: float
    batch_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class BatchEvaluation:
    """Explainable decision returned by `evaluate_two_order_batch`."""

    compatible: bool
    rejection_reason: str | None = None
    existing_sequence: int | None = None
    candidate_sequence: int | None = None
    combined_route_km: float | None = None
    existing_solo_km: float | None = None
    candidate_solo_km: float | None = None
    extra_distance_km: float | None = None
    detour_ratio: float | None = None
    route_savings_km: float | None = None


def _road_km(
    lat1: float,
    lng1: float,
    lat2: float,
    lng2: float,
    road_factor: float,
) -> float:
    return haversine_km(lat1, lng1, lat2, lng2) * road_factor


def evaluate_two_order_batch(
    *,
    existing: BatchOrderPoint,
    candidate: BatchOrderPoint,
    rider_capacity: int,
    rider_lat: float | None = None,
    rider_lng: float | None = None,
    existing_load_count: int = 1,
    allow_existing_batch_partner: bool = False,
    settings: Settings,
) -> BatchEvaluation:
    """Evaluate conservative route compatibility for a two-order batch.

    Invariants enforced:
      - Rider capacity must be >= 2 and total load after batching must be <= 2.
      - Existing order must still be READY (never picked up) and not already batched
        (unless completing the exact already-paired two-order batch).
      - Same restaurant by default (or pickup distance within threshold when relaxed).
      - Dropoff separation must stay within `batch_max_dropoff_distance_km`.
      - Both delivery permutations (existing→candidate and candidate→existing) are
        evaluated; the shorter combined route is chosen (ties favor existing order).
      - Additional distance and detour ratio imposed on the existing order must stay
        within configured bounds.
    """
    if rider_capacity < 2:
        return BatchEvaluation(compatible=False, rejection_reason="rider_capacity_too_low")
    if existing_load_count >= settings.batch_max_orders_per_batch:
        return BatchEvaluation(compatible=False, rejection_reason="max_batch_size_exceeded")
    if existing.order_id == candidate.order_id:
        return BatchEvaluation(compatible=False, rejection_reason="same_order")
    if existing.status != OrderStatus.READY:
        return BatchEvaluation(
            compatible=False,
            rejection_reason="existing_order_not_batchable_status",
        )
    if candidate.status != OrderStatus.READY:
        return BatchEvaluation(
            compatible=False,
            rejection_reason="candidate_order_not_batchable_status",
        )
    if existing.batch_id is not None and not allow_existing_batch_partner:
        return BatchEvaluation(compatible=False, rejection_reason="existing_order_already_batched")

    pickup_dist_km = haversine_km(
        existing.pickup_lat,
        existing.pickup_lng,
        candidate.pickup_lat,
        candidate.pickup_lng,
    )
    if settings.batch_require_same_restaurant and existing.restaurant_id != candidate.restaurant_id:
        return BatchEvaluation(compatible=False, rejection_reason="different_restaurant")
    if pickup_dist_km > settings.batch_max_pickup_distance_km:
        return BatchEvaluation(compatible=False, rejection_reason="pickup_too_far")

    dropoff_dist_km = haversine_km(
        existing.delivery_lat,
        existing.delivery_lng,
        candidate.delivery_lat,
        candidate.delivery_lng,
    )
    if dropoff_dist_km > settings.batch_max_dropoff_distance_km:
        return BatchEvaluation(compatible=False, rejection_reason="dropoff_too_far")

    road_factor = settings.eta_road_distance_factor

    # Determine rider-to-pickup approach distance. When pickups differ, pick the
    # shorter pickup sequence (existing pickup -> candidate pickup vs reverse).
    if rider_lat is not None and rider_lng is not None:
        r_to_pe = _road_km(
            rider_lat, rider_lng, existing.pickup_lat, existing.pickup_lng, road_factor
        )
        r_to_pc = _road_km(
            rider_lat, rider_lng, candidate.pickup_lat, candidate.pickup_lng, road_factor
        )
    else:
        r_to_pe = 0.0
        r_to_pc = 0.0

    pe_to_pc = _road_km(
        existing.pickup_lat,
        existing.pickup_lng,
        candidate.pickup_lat,
        candidate.pickup_lng,
        road_factor,
    )

    if r_to_pe + pe_to_pc <= r_to_pc + pe_to_pc:
        pickup_approach_km = r_to_pe + pe_to_pc
        last_pickup_lat, last_pickup_lng = candidate.pickup_lat, candidate.pickup_lng
    else:
        pickup_approach_km = r_to_pc + pe_to_pc
        last_pickup_lat, last_pickup_lng = existing.pickup_lat, existing.pickup_lng

    existing_solo_km = _road_km(
        existing.pickup_lat,
        existing.pickup_lng,
        existing.delivery_lat,
        existing.delivery_lng,
        road_factor,
    )
    candidate_solo_km = _road_km(
        candidate.pickup_lat,
        candidate.pickup_lng,
        candidate.delivery_lat,
        candidate.delivery_lng,
        road_factor,
    )

    lp_to_de = _road_km(
        last_pickup_lat, last_pickup_lng, existing.delivery_lat, existing.delivery_lng, road_factor
    )
    lp_to_dc = _road_km(
        last_pickup_lat,
        last_pickup_lng,
        candidate.delivery_lat,
        candidate.delivery_lng,
        road_factor,
    )
    de_to_dc = _road_km(
        existing.delivery_lat,
        existing.delivery_lng,
        candidate.delivery_lat,
        candidate.delivery_lng,
        road_factor,
    )

    # Permutation A: existing stop 1, candidate stop 2
    perm_a_combined = pickup_approach_km + lp_to_de + de_to_dc
    perm_a_existing_leg = pe_to_pc + lp_to_de

    # Permutation B: candidate stop 1, existing stop 2
    perm_b_combined = pickup_approach_km + lp_to_dc + de_to_dc
    perm_b_existing_leg = pe_to_pc + lp_to_dc + de_to_dc

    # Choose shortest combined route; ties keep existing order first for fairness.
    if perm_a_combined <= perm_b_combined:
        existing_seq, candidate_seq = 1, 2
        combined_km = perm_a_combined
        existing_in_batch_km = perm_a_existing_leg
    else:
        existing_seq, candidate_seq = 2, 1
        combined_km = perm_b_combined
        existing_in_batch_km = perm_b_existing_leg

    extra_km = max(0.0, existing_in_batch_km - existing_solo_km)
    detour_ratio = existing_in_batch_km / existing_solo_km if existing_solo_km > 0.001 else 1.0

    if extra_km > settings.batch_max_extra_distance_km:
        return BatchEvaluation(
            compatible=False,
            rejection_reason="detour_distance_exceeded",
            existing_sequence=existing_seq,
            candidate_sequence=candidate_seq,
            combined_route_km=round(combined_km, 3),
            existing_solo_km=round(existing_solo_km, 3),
            candidate_solo_km=round(candidate_solo_km, 3),
            extra_distance_km=round(extra_km, 3),
            detour_ratio=round(detour_ratio, 3),
        )

    if detour_ratio > settings.batch_max_detour_ratio:
        return BatchEvaluation(
            compatible=False,
            rejection_reason="detour_ratio_exceeded",
            existing_sequence=existing_seq,
            candidate_sequence=candidate_seq,
            combined_route_km=round(combined_km, 3),
            existing_solo_km=round(existing_solo_km, 3),
            candidate_solo_km=round(candidate_solo_km, 3),
            extra_distance_km=round(extra_km, 3),
            detour_ratio=round(detour_ratio, 3),
        )

    solo_total_km = (r_to_pe + existing_solo_km) + (r_to_pc + candidate_solo_km)
    route_savings_km = max(0.0, solo_total_km - combined_km)

    return BatchEvaluation(
        compatible=True,
        rejection_reason=None,
        existing_sequence=existing_seq,
        candidate_sequence=candidate_seq,
        combined_route_km=round(combined_km, 3),
        existing_solo_km=round(existing_solo_km, 3),
        candidate_solo_km=round(candidate_solo_km, 3),
        extra_distance_km=round(extra_km, 3),
        detour_ratio=round(detour_ratio, 3),
        route_savings_km=round(route_savings_km, 3),
    )
