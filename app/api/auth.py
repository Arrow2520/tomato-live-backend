"""Authentication API routes (register, login, current user)."""

from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response, status
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.core.auth import get_current_user
from app.core.rate_limit import enforce_rate_limit, get_client_ip
from app.database import get_db_session
from app.models.user import User
from app.redis_client import get_redis
from app.schemas.auth import LoginRequest, RegisterRequest, TokenResponse, UserResponse
from app.schemas.common import ErrorResponse
from app.services.auth_service import authenticate_user, register_customer

router = APIRouter(prefix="/api/auth", tags=["Auth"])


@router.post(
    "/register",
    response_model=UserResponse,
    status_code=status.HTTP_201_CREATED,
    responses={
        409: {"model": ErrorResponse, "description": "Email already registered"},
        422: {"model": ErrorResponse, "description": "Validation error"},
        429: {"model": ErrorResponse, "description": "Rate limit exceeded"},
    },
    summary="Register a customer account",
)
async def register(
    payload: RegisterRequest,
    request: Request,
    response: Response,
    session: Annotated[AsyncSession, Depends(get_db_session)],
    redis_client: Annotated[Redis, Depends(get_redis)],
) -> UserResponse:
    """Create a CUSTOMER account and matching customer profile."""
    settings: Settings = request.app.state.settings
    await enforce_rate_limit(
        redis_client,
        enabled=settings.enable_rate_limiting,
        scope="auth",
        identifier=f"ip:{get_client_ip(request)}",
        limit=settings.auth_requests_per_minute,
        response=response,
    )
    user = await register_customer(
        session,
        email=payload.email,
        password=payload.password,
    )
    return UserResponse.model_validate(user)


@router.post(
    "/login",
    response_model=TokenResponse,
    responses={
        401: {"model": ErrorResponse, "description": "Invalid credentials or inactive account"},
        422: {"model": ErrorResponse, "description": "Validation error"},
        429: {"model": ErrorResponse, "description": "Rate limit exceeded"},
    },
    summary="Authenticate and obtain a bearer JWT",
)
async def login(
    payload: LoginRequest,
    request: Request,
    response: Response,
    session: Annotated[AsyncSession, Depends(get_db_session)],
    redis_client: Annotated[Redis, Depends(get_redis)],
) -> TokenResponse:
    """Authenticate an active password-enabled user and return an HS256 JWT."""
    settings: Settings = request.app.state.settings
    await enforce_rate_limit(
        redis_client,
        enabled=settings.enable_rate_limiting,
        scope="auth",
        identifier=f"ip:{get_client_ip(request)}",
        limit=settings.auth_requests_per_minute,
        response=response,
    )
    return await authenticate_user(
        session,
        email=payload.email,
        password=payload.password,
        settings=settings,
    )


@router.get(
    "/me",
    response_model=UserResponse,
    responses={401: {"model": ErrorResponse, "description": "Authentication required"}},
    summary="Get the currently authenticated user",
)
async def me(current_user: Annotated[User, Depends(get_current_user)]) -> UserResponse:
    """Return safe profile details for the authenticated user."""
    return UserResponse.model_validate(current_user)
