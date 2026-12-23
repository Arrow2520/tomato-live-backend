"""Rider location ingestion, active offer listing, and offer acceptance endpoints."""

import logging
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.core.auth import require_roles
from app.core.exceptions import AppError
from app.core.rate_limit import enforce_rate_limit
from app.database import get_db_session
from app.models.user import User, UserRole
from app.redis_client import get_redis
from app.schemas.common import ErrorResponse
from app.schemas.orders import OrderResponse
from app.schemas.riders import (
    RiderLocationUpdateRequest,
    RiderLocationUpdateResponse,
    RiderOffersResponse,
)
from app.services.location_service import update_rider_location
from app.services.offer_service import accept_rider_offer, get_rider_offers
from app.services.tracking_pubsub import publish_rider_location_events
from app.services.tracking_service import get_active_order_ids_for_rider

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/riders", tags=["Riders"])


def _ensure_self_rider(current_user: User, rider_id: UUID) -> None:
    if current_user.id != rider_id:
        raise AppError(
            status_code=403,
            code="FORBIDDEN",
            message="Riders may only access or update their own resource.",
        )


@router.post(
    "/{rider_id}/location",
    response_model=RiderLocationUpdateResponse,
    responses={
        401: {"model": ErrorResponse, "description": "Authentication required"},
        403: {"model": ErrorResponse, "description": "Rider identity mismatch or wrong role"},
        422: {"model": ErrorResponse, "description": "Invalid coordinates"},
        429: {"model": ErrorResponse, "description": "Rate limit exceeded"},
        503: {"model": ErrorResponse, "description": "Redis unavailable"},
    },
    summary="Update rider live location and online presence",
)
async def update_location_endpoint(
    rider_id: UUID,
    payload: RiderLocationUpdateRequest,
    request: Request,
    response: Response,
    current_user: Annotated[User, Depends(require_roles(UserRole.RIDER))],
    redis_client: Annotated[Redis, Depends(get_redis)],
) -> RiderLocationUpdateResponse:
    """Ingest a rider location ping into Redis GEO and refresh presence TTL."""
    _ensure_self_rider(current_user, rider_id)
    settings: Settings = request.app.state.settings
    await enforce_rate_limit(
        redis_client,
        enabled=settings.enable_rate_limiting,
        scope="location",
        identifier=f"user:{current_user.id}",
        limit=settings.rider_location_requests_per_minute,
        response=response,
    )

    try:
        last_seen = await update_rider_location(
            redis_client,
            rider_id,
            payload.lat,
            payload.lng,
            offline_timeout_seconds=settings.rider_offline_timeout_seconds,
        )
    except (RedisError, OSError) as exc:
        logger.warning(
            "Failed to persist rider location in Redis",
            extra={"error": type(exc).__name__, "rider_id": str(rider_id)},
        )
        raise AppError(
            status_code=503,
            code="REDIS_UNAVAILABLE",
            message="Unable to update rider location right now.",
        ) from exc

    # Notify active assigned orders only (READY/PICKED_UP). Failures never fail the ping.
    sessionmaker: async_sessionmaker[AsyncSession] = request.app.state.db_sessionmaker
    try:
        active_order_ids = await get_active_order_ids_for_rider(sessionmaker, rider_id)
        await publish_rider_location_events(redis_client, active_order_ids)
    except (SQLAlchemyError, OSError) as exc:
        logger.warning(
            "Failed to look up active orders for rider location broadcast",
            extra={"error": type(exc).__name__, "rider_id": str(rider_id)},
        )

    return RiderLocationUpdateResponse(
        rider_id=rider_id,
        lat=payload.lat,
        lng=payload.lng,
        last_seen=last_seen,
        online_ttl_seconds=settings.rider_offline_timeout_seconds,
    )


@router.get(
    "/{rider_id}/offers",
    response_model=RiderOffersResponse,
    responses={
        401: {"model": ErrorResponse, "description": "Authentication required"},
        403: {"model": ErrorResponse, "description": "Rider identity mismatch or wrong role"},
    },
    summary="List currently valid pending dispatch offers for a rider",
)
async def list_offers_endpoint(
    rider_id: UUID,
    current_user: Annotated[User, Depends(require_roles(UserRole.RIDER))],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> RiderOffersResponse:
    """Return unexpired PENDING offers addressed to the authenticated rider."""
    _ensure_self_rider(current_user, rider_id)
    return await get_rider_offers(session, rider_id=rider_id)


@router.post(
    "/{rider_id}/offers/{offer_id}/accept",
    response_model=OrderResponse,
    responses={
        401: {"model": ErrorResponse, "description": "Authentication required"},
        403: {"model": ErrorResponse, "description": "Offer belongs to another rider"},
        404: {"model": ErrorResponse, "description": "Offer not found"},
        409: {
            "model": ErrorResponse,
            "description": (
                "Offer expired, unavailable, already assigned, rider offline, or capacity exceeded"
            ),
        },
        503: {"model": ErrorResponse, "description": "Redis unavailable"},
    },
    summary="Accept a pending dispatch offer",
)
async def accept_offer_endpoint(
    rider_id: UUID,
    offer_id: UUID,
    request: Request,
    current_user: Annotated[User, Depends(require_roles(UserRole.RIDER))],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    redis_client: Annotated[Redis, Depends(get_redis)],
) -> OrderResponse:
    """Atomically accept a pending offer and convert its reservation into an active assignment."""
    _ensure_self_rider(current_user, rider_id)
    settings: Settings = request.app.state.settings
    order = await accept_rider_offer(
        session,
        redis_client,
        rider_user=current_user,
        offer_id=offer_id,
        settings=settings,
    )
    return OrderResponse.model_validate(order)
