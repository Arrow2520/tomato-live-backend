"""Order management API endpoints."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Request, Response, status
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.core.auth import get_current_user, require_roles
from app.core.rate_limit import enforce_rate_limit
from app.database import get_db_session
from app.models.user import User, UserRole
from app.redis_client import get_redis
from app.schemas.common import ErrorResponse
from app.schemas.orders import OrderCreateRequest, OrderResponse, OrderStatusUpdateRequest
from app.services.order_service import create_order, get_order_for_user, transition_order_status

router = APIRouter(prefix="/api/orders", tags=["Orders"])


@router.post(
    "",
    response_model=OrderResponse,
    status_code=status.HTTP_201_CREATED,
    responses={
        200: {"model": OrderResponse, "description": "Idempotent replay returned existing order"},
        400: {"model": ErrorResponse, "description": "Missing or invalid Idempotency-Key header"},
        401: {"model": ErrorResponse, "description": "Authentication required"},
        403: {"model": ErrorResponse, "description": "Forbidden role or customer_id mismatch"},
        404: {"model": ErrorResponse, "description": "Restaurant not found"},
        409: {"model": ErrorResponse, "description": "Idempotency conflict or inactive restaurant"},
        422: {"model": ErrorResponse, "description": "Validation error"},
        429: {"model": ErrorResponse, "description": "Rate limit exceeded"},
    },
    summary="Create an order idempotently",
)
async def create_order_endpoint(
    payload: OrderCreateRequest,
    request: Request,
    response: Response,
    current_user: Annotated[User, Depends(require_roles(UserRole.CUSTOMER))],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    redis_client: Annotated[Redis, Depends(get_redis)],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> OrderResponse:
    """Create a new order for the authenticated customer (HTTP 201) or replay existing (200)."""
    settings: Settings = request.app.state.settings
    await enforce_rate_limit(
        redis_client,
        enabled=settings.enable_rate_limiting,
        scope="orders",
        identifier=f"user:{current_user.id}",
        limit=settings.order_creation_requests_per_minute,
        response=response,
    )
    order, created = await create_order(
        session,
        current_user=current_user,
        payload=payload,
        raw_idempotency_key=idempotency_key,
    )
    if not created:
        response.status_code = status.HTTP_200_OK
    return OrderResponse.model_validate(order)


@router.get(
    "/{order_id}",
    response_model=OrderResponse,
    responses={
        401: {"model": ErrorResponse, "description": "Authentication required"},
        403: {"model": ErrorResponse, "description": "Not permitted to view this order"},
        404: {"model": ErrorResponse, "description": "Order not found"},
    },
    summary="Retrieve an order by ID",
)
async def get_order_endpoint(
    order_id: UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> OrderResponse:
    """Fetch order details visible to the authenticated customer, restaurant, rider, or admin."""
    order = await get_order_for_user(
        session,
        order_id=order_id,
        current_user=current_user,
    )
    return OrderResponse.model_validate(order)


@router.post(
    "/{order_id}/status",
    response_model=OrderResponse,
    responses={
        401: {"model": ErrorResponse, "description": "Authentication required"},
        403: {"model": ErrorResponse, "description": "Not permitted to perform transition"},
        404: {"model": ErrorResponse, "description": "Order not found"},
        409: {"model": ErrorResponse, "description": "Invalid transition or unmet precondition"},
        422: {"model": ErrorResponse, "description": "Validation error"},
    },
    summary="Transition an order status",
)
async def update_order_status_endpoint(
    order_id: UUID,
    payload: OrderStatusUpdateRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    redis_client: Annotated[Redis, Depends(get_redis)],
) -> OrderResponse:
    """Apply a concurrency-safe order state machine transition."""
    order = await transition_order_status(
        session,
        order_id=order_id,
        current_user=current_user,
        payload=payload,
        redis_client=redis_client,
    )
    return OrderResponse.model_validate(order)
