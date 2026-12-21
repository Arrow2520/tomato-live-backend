"""Authentication API routes (register, login, current user)."""

from typing import Annotated

from fastapi import APIRouter, Depends, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.core.auth import get_current_user
from app.database import get_db_session
from app.models.user import User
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
    },
    summary="Register a customer account",
)
async def register(
    payload: RegisterRequest,
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> UserResponse:
    """Create a CUSTOMER account and matching customer profile."""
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
    },
    summary="Authenticate and obtain a bearer JWT",
)
async def login(
    payload: LoginRequest,
    request: Request,
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> TokenResponse:
    """Authenticate an active password-enabled user and return an HS256 JWT."""
    settings: Settings = request.app.state.settings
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
