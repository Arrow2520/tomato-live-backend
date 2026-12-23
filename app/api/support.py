"""AI-powered customer support endpoint (POST /api/support/ask)."""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request, Response
from fastapi.security import HTTPAuthorizationCredentials
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.core.auth import bearer_scheme
from app.core.rate_limit import enforce_rate_limit
from app.redis_client import get_redis
from app.schemas.common import ErrorResponse
from app.schemas.support import SupportAskRequest, SupportAskResponse
from app.services.support_service import ask_support, authorize_support_request

router = APIRouter(prefix="/api/support", tags=["Support"])


@router.post(
    "/ask",
    response_model=SupportAskResponse,
    responses={
        401: {"model": ErrorResponse, "description": "Authentication required"},
        403: {"model": ErrorResponse, "description": "Forbidden role or order ownership mismatch"},
        404: {"model": ErrorResponse, "description": "Order not found"},
        422: {"model": ErrorResponse, "description": "Validation error"},
        429: {"model": ErrorResponse, "description": "Rate limit exceeded"},
    },
    summary="Ask AI customer support about an order",
)
async def ask_support_endpoint(
    payload: SupportAskRequest,
    request: Request,
    response: Response,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_scheme)],
    redis_client: Annotated[Redis, Depends(get_redis)],
) -> SupportAskResponse:
    """Answer order status and delay questions via grounded Groq local tool calling.

    Authenticates and authorizes using a short-lived database session that closes
    BEFORE contacting Groq so no pooled connection is held across external I/O.
    """
    settings: Settings = request.app.state.settings
    sessionmaker: async_sessionmaker[AsyncSession] = request.app.state.db_sessionmaker
    groq_client: Any | None = getattr(request.app.state, "groq_client", None)
    raw_token = (
        credentials.credentials
        if credentials is not None and credentials.scheme.lower() == "bearer"
        else None
    )

    user_id, user_role = await authorize_support_request(
        sessionmaker,
        raw_token=raw_token,
        order_id=payload.order_id,
        settings=settings,
    )

    await enforce_rate_limit(
        redis_client,
        enabled=settings.enable_rate_limiting,
        scope="support",
        identifier=f"user:{user_id}",
        limit=settings.support_requests_per_minute,
        response=response,
    )

    return await ask_support(
        sessionmaker,
        redis_client,
        groq_client,
        current_user_id=user_id,
        current_user_role=user_role,
        order_id=payload.order_id,
        question=payload.question,
        settings=settings,
    )
