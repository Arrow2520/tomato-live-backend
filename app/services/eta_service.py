"""Distance-based ETA estimation using Haversine great-circle distance.

Produces approximate nonnegative integer-second estimates without external routing
APIs or traffic data.
"""

import math
from uuid import UUID

from app.models.order import OrderStatus

EARTH_RADIUS_KM = 6371.0


def _validate_coord(lat: float, lng: float) -> None:
    if not (math.isfinite(lat) and math.isfinite(lng)):
        raise ValueError("Coordinates must be finite numbers.")
    if not (-90.0 <= lat <= 90.0):
        raise ValueError("Latitude must be between -90 and 90 degrees.")
    if not (-180.0 <= lng <= 180.0):
        raise ValueError("Longitude must be between -180 and 180 degrees.")


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Calculate the great-circle distance in kilometers between two coordinates."""
    _validate_coord(lat1, lng1)
    _validate_coord(lat2, lng2)

    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lambda = math.radians(lng2 - lng1)

    sin_half_phi = math.sin(d_phi / 2.0)
    sin_half_lambda = math.sin(d_lambda / 2.0)
    a = sin_half_phi * sin_half_phi + math.cos(phi1) * math.cos(phi2) * (
        sin_half_lambda * sin_half_lambda
    )
    clamped = min(1.0, max(0.0, a))
    return 2.0 * EARTH_RADIUS_KM * math.asin(math.sqrt(clamped))


def estimate_order_eta(
    *,
    status: OrderStatus,
    rider_id: UUID | None,
    rider_online: bool | None,
    rider_lat: float | None,
    rider_lng: float | None,
    pickup_lat: float,
    pickup_lng: float,
    delivery_lat: float,
    delivery_lng: float,
    average_speed_kmh: float = 20.0,
    road_distance_factor: float = 1.3,
    pickup_buffer_seconds: int = 120,
) -> tuple[int | None, str]:
    """Return `(eta_seconds, eta_reason)` using approximate Haversine travel time."""
    if not math.isfinite(average_speed_kmh) or average_speed_kmh <= 0:
        raise ValueError("average_speed_kmh must be a positive finite number.")
    if not math.isfinite(road_distance_factor) or road_distance_factor < 1.0:
        raise ValueError("road_distance_factor must be a finite number >= 1.0.")
    if pickup_buffer_seconds < 0:
        raise ValueError("pickup_buffer_seconds must be nonnegative.")

    if status == OrderStatus.DELIVERED:
        return 0, "DELIVERED"
    if status == OrderStatus.CANCELLED:
        return None, "ORDER_CANCELLED"
    if status in (OrderStatus.PLACED, OrderStatus.ACCEPTED):
        return None, "AWAITING_PREPARATION"
    if status == OrderStatus.READY and rider_id is None:
        return None, "AWAITING_RIDER"

    if rider_online is not True:
        return None, "RIDER_OFFLINE"
    if rider_lat is None or rider_lng is None:
        return None, "LOCATION_UNAVAILABLE"

    if status == OrderStatus.READY:
        distance_km = (
            haversine_km(rider_lat, rider_lng, pickup_lat, pickup_lng)
            + haversine_km(pickup_lat, pickup_lng, delivery_lat, delivery_lng)
        ) * road_distance_factor
        travel_seconds = (distance_km / average_speed_kmh) * 3600.0
        return max(0, round(travel_seconds) + pickup_buffer_seconds), "ESTIMATED"

    if status == OrderStatus.PICKED_UP:
        distance_km = (
            haversine_km(rider_lat, rider_lng, delivery_lat, delivery_lng) * road_distance_factor
        )
        travel_seconds = (distance_km / average_speed_kmh) * 3600.0
        return max(0, round(travel_seconds)), "ESTIMATED"

    return None, "UNAVAILABLE"


def estimate_batched_second_stop_eta(
    *,
    status: OrderStatus,
    rider_online: bool | None,
    rider_lat: float | None,
    rider_lng: float | None,
    pickup_lat: float,
    pickup_lng: float,
    first_stop_lat: float,
    first_stop_lng: float,
    first_stop_status: OrderStatus,
    delivery_lat: float,
    delivery_lng: float,
    average_speed_kmh: float = 20.0,
    road_distance_factor: float = 1.3,
    pickup_buffer_seconds: int = 120,
    handoff_buffer_seconds: int = 60,
) -> tuple[int | None, str]:
    """Estimate ETA for the 2nd delivery stop of a two-order batch.

    Includes travel to the preceding active stop plus a small dropoff handoff buffer.
    """
    if rider_online is not True:
        return None, "RIDER_OFFLINE"
    if rider_lat is None or rider_lng is None:
        return None, "LOCATION_UNAVAILABLE"

    if status == OrderStatus.READY:
        distance_km = (
            haversine_km(rider_lat, rider_lng, pickup_lat, pickup_lng)
            + haversine_km(pickup_lat, pickup_lng, first_stop_lat, first_stop_lng)
            + haversine_km(first_stop_lat, first_stop_lng, delivery_lat, delivery_lng)
        ) * road_distance_factor
        travel_seconds = (distance_km / average_speed_kmh) * 3600.0
        return (
            max(0, round(travel_seconds) + pickup_buffer_seconds + handoff_buffer_seconds),
            "ESTIMATED_BATCHED",
        )

    if status == OrderStatus.PICKED_UP:
        if first_stop_status == OrderStatus.READY:
            distance_km = (
                haversine_km(rider_lat, rider_lng, pickup_lat, pickup_lng)
                + haversine_km(pickup_lat, pickup_lng, first_stop_lat, first_stop_lng)
                + haversine_km(first_stop_lat, first_stop_lng, delivery_lat, delivery_lng)
            ) * road_distance_factor
            extra_buffer = pickup_buffer_seconds + handoff_buffer_seconds
        else:
            distance_km = (
                haversine_km(rider_lat, rider_lng, first_stop_lat, first_stop_lng)
                + haversine_km(first_stop_lat, first_stop_lng, delivery_lat, delivery_lng)
            ) * road_distance_factor
            extra_buffer = handoff_buffer_seconds
        travel_seconds = (distance_km / average_speed_kmh) * 3600.0
        return max(0, round(travel_seconds) + extra_buffer), "ESTIMATED_BATCHED"

    return None, "UNAVAILABLE"
